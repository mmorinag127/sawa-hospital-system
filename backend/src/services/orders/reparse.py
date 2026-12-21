"""Reparse and deferred result execution."""

from src.staging_data import order_runtime_setting as _runtime_setting
from typing import Any, Optional
from pathlib import Path
from copy import deepcopy
import json
import os
from src.workers.ingest_mail_adapter import IngestEmailPayload, parse_ingest_payload
from loguru import logger
from datetime import date, datetime
from sqlalchemy import delete
from src.db import session_scope
from src.models.order import Order, OrderLine
from src.models.ocr_job import OcrJob
from src.services.notification_service import record_event
from src.services import fax_extractor
from src.services import apply_gate_service, draft_sheet_service
from src.services.fax_extractor import extract_fax_data
from src.services.fax_parser import parse_order_lines
from src.services.ingest_policy import parse_date_string, month_id_from_dates, require_explicit_ingest_week
from src.services.ocr_job_service import (
    update_job,
    get_job as get_ocr_job,
    get_job_request_mode,
    capture_own_reparse_request,
    own_pipeline_delivery_matches,
    OwnPipelineLineageError,
)
from src.services.ocr_pipeline_service import (
    OCRPipelineOutputPendingError,
    run_ocr_pipeline,
)
from src.services.order_serialization_service import serialize_order
from src.services.workflow_attempt_guard_service import (
    nonworkflow_execution_context,
    current_nonworkflow_execution,
    advance_nonworkflow_order_input,
    processing_start_pdf_receipt,
    is_selected_pdf_failure,
)
from .current_sheet import _resolve_reparse_current_sheet_baseline_rows
from .hakodate import _classify_owned_evidence_payload
from .ingest import (
    _capture_nonworkflow_order_execution,
    _captured_order_document_selection,
    _run_roi_ocr_pipeline,
    create_order_from_ingest,
)
from .llm_review import _resolve_reparse_llm_pdf_bytes
from .menu_position import (
    _apply_menu_matching,
    _build_position_entries_for_lines,
    _build_position_menu_entries_safe,
    _build_reparse_position_menu_entries,
    _collect_line_dates_for_position_scope,
    _filter_position_menu_entries_by_dates,
    _resolve_llm_expected_row_count,
)
from .order_config import _resolve_preferred_template_ids, _resolve_reparse_own_week
from .pipeline_payload import (
    _load_existing_first_pass_payload_for_reparse,
    _load_pipeline_output_with_retry,
    _output_is_pending,
    _payload_has_first_pass_ocr_content,
    _resolve_own_resume_first_pass,
)
from .primitives import (
    _apply_system_managed_order_week_code,
    _build_markdown_table_string,
    _make_line_id,
    _normalize_auto_week_value_for_order,
    _normalize_sheet_week_candidate,
    _parse_date_value,
    _read_reparse_bool_env,
    _row_fields_from_template,
    _sheet_header_from_template,
    _snapshot_raw_ocr_payload,
)
from .projection import (
    _canonical_quantity_cell_issues,
    _extract_first_pass_rows_from_payload,
    _project_payload_display_cells_onto_sheet_row_lists,
)
from .reparse_prompts import (
    RemovedOcrProviderError,
    _augment_llm_reparse_audit_with_structural_feedback,
    _build_deterministic_llm_reparse_feedback,
    _build_llm_assist_prompt,
    _build_quantity_only_repair_prompts,
    _build_reparse_quantity_rules,
    _compact_debug_lines,
    _compact_debug_rows,
    _debug_text_max_chars,
    _estimate_reparse_llm_cost,
    _evaluate_reparse_line_count_regression,
    _llm_reparse_audit_requires_second_pass,
    _llm_reparse_audit_requires_structural_repair_prompt,
    _normalize_reparse_provider,
    _resolve_llm_audit_cluster_fill_decision,
    _resolve_provider_model_name,
    _resolve_reparse_baseline_rows_for_structure,
    _resolve_reparse_llm_baseline,
    _resolve_reparse_prompt_text,
    _run_optional_llm_reparse_audit,
    _should_use_gemini_pro_repair_pass,
    _truncate_debug_text,
)
from .reparse_quality import (
    _build_reparse_authoritative_quantity_baseline_rows,
    _evaluate_quantity_only_rows_quality,
    _is_reparse_quality_improved,
    _is_soft_warning_validation_error,
    _merge_llm_quantity_only_rows_with_pipeline,
    _project_quantity_only_rows_onto_structural_rows,
    _realign_quantity_only_rows_to_structural_blank_anchors,
    _rows_look_like_quantity_only,
    _sanitize_reparse_line_quantities,
    _should_project_quantity_rows_to_structural_rows,
    _validate_and_merge_reparse_full_table_candidate,
    _validate_reparse_blank_anchor_drift,
    _validate_reparse_date_anchor_stability,
    _validate_reparse_lines_against_weekly_menu,
)
from .repository import (
    _ensure_unique_line_ids,
    _line_digest,
    _save_order_ocr_cache,
    persist_ocr_evidence_run,
)
from .review_apply import _validate_structural_projection_requires_manual_review
from .revisions import _append_edited_ocr_revision, _order_context_conflict_detail, _sheet_digest
from .runtime import (
    _build_reparse_request_metadata,
    _captured_reparse_read_input,
    _extract_reparse_request_kwargs_from_job,
    _mark_reparse_job_awaiting_output,
    _ocr_result_transaction,
    _read_reparse_output_recovery_grace_seconds,
    _run_reparse_with_heartbeat,
    _update_ocr_execution_job,
    _update_reparse_job_progress,
    _workflow_attempt_write_fence,
    _workflow_ocr_attempt_id,
    _workflow_ocr_revision,
    is_own_pending_ocr_result,
    workflow_ocr_write_context,
)
from .sheet_cells import (
    _CanonicalOcrProjectionError,
    _canonicalize_block_helper_display_rows,
    _collect_sheet_dates_from_payload,
    _extract_sheet_rows_from_payload,
    _extract_sheet_rows_from_payload_uncanonicalized,
    _sanitize_semantic_sheet_rows,
)
from .workflow import (
    _complete_ocr_rerun_in_session,
    _finalize_async_first_pass_side_effects,
    _pending_request_matches,
    _persist_ocr_rerun_completion,
    _reconcile_finished_ocr_rerun,
    _resolve_message_id_for_ocr_job,
)


def _reconcile_finished_llm_reparse(
    order_id: str, *, job: dict[str, Any], output_ref: str, payload: dict[str, Any],
) -> bool:
    execution = current_nonworkflow_execution()
    job_id = job.get("id")
    if (
        execution is None or execution.get("job_id") != job_id
        or execution.get("order_id") != order_id
        or (job.get("metrics") or {}).get("workflow_attempt_id") is not None
    ):
        return False
    if not _payload_has_first_pass_ocr_content(payload):
        result, _error = _persist_ocr_rerun_completion(
            order_id, job_id, payload, error="first_pass_ocr_missing",
            output_reference=output_ref, metrics_patch={"request_mode": "llm_reparse"},
        )
    else:
        pending_receipt = (job.get("metrics") or {}).get("pending_receipt")
        try:
            request_kwargs = _extract_reparse_request_kwargs_from_job(job)
        except ValueError:
            return False
        if pending_receipt is not None:
            if (
                not is_own_pending_ocr_result(
                    {"outcome": "pending", "status": job.get("status"), "output_reference": output_ref, "pending_receipt": pending_receipt},
                    order_id=order_id, job_id=job_id, execution_id=execution.get("execution_id"),
                )
                or not isinstance(pending_receipt.get("request_kwargs"), dict)
                or set(pending_receipt["request_kwargs"]) != {"ocr_prompt", "prompt_preset", "ocr_provider", "ocr_model", "llm_assist"}
            ):
                return False
            with session_scope() as session:
                if not _workflow_attempt_write_fence(session, job_id, order_id):
                    return False
                current_job = session.get(OcrJob, job_id)
                if (
                    current_job is None
                    or (current_job.metrics or {}).get("pending_receipt") != pending_receipt
                    or not own_pipeline_delivery_matches(current_job, pending_receipt.get("input_reference"), output_ref)
                    or not _pending_request_matches(current_job.metrics, pending_receipt)
                ):
                    return False
            request_kwargs = deepcopy(pending_receipt["request_kwargs"])
        updated = update_job(
            job_id, status="recovering", output_reference=output_ref,
            metrics={"processing_stage": "ocr_pipeline", "result_state": "recovering"},
        )
        if updated is None:
            return False
        try:
            result, error = reparse_order(
                order_id, **request_kwargs,
                resume_first_pass_payload=payload, resume_first_pass_output_reference=output_ref,
                selected_document_id=(pending_receipt or {}).get("selected_document_id"),
                ocr_job_id=job_id, workflow_attempt_id=None, expected_workflow_revision=None,
            )
            if error is None and is_own_pending_ocr_result(
                result, order_id=order_id, job_id=job_id,
                execution_id=execution.get("execution_id"),
            ):
                return False
            if not isinstance((result or {}).get("terminal_receipt"), dict):
                if not error:
                    raise ValueError("llm_reparse_terminal_receipt_missing")
                result, _error = _persist_ocr_rerun_completion(
                    order_id, job_id, payload, error=error, output_reference=output_ref,
                    metrics_patch={"request_mode": "llm_reparse"},
                )
        except Exception as exc:
            result, _error = _persist_ocr_rerun_completion(
                order_id, job_id, payload, error=f"llm_reparse_resume_failed:{exc}",
                output_reference=output_ref, metrics_patch={"request_mode": "llm_reparse"},
            )
    receipt = (result or {}).get("terminal_receipt")
    own_evidence_id = (result or {}).get("reparse_evidence_run_id") or (result or {}).get("id")
    return (
        isinstance(receipt, dict) and receipt.get("job_id") == job_id
        and receipt.get("execution_id") == execution.get("execution_id")
        and receipt.get("evidence_run_id") == own_evidence_id
        and receipt.get("status") in {"done", "failed"}
    )


def reconcile_pending_workflow_reparse(job, pending_receipt):
    try:
        return _reconcile_pending_workflow_reparse_with_input(job, pending_receipt)
    except ValueError as exc:
        if not is_selected_pdf_failure(exc) or not isinstance(pending_receipt, dict):
            raise
        order_id, job_id = pending_receipt.get("order_id"), pending_receipt.get("job_id")
        with workflow_ocr_write_context(pending_receipt.get("workflow_attempt_id"), pending_receipt.get("workflow_revision"), job_id, order_id):
            try:
                result, _error = _persist_ocr_rerun_completion(order_id, job_id, None, error=str(exc))
            except ValueError:
                return False
        return isinstance((result or {}).get("terminal_receipt"), dict)


def _reconcile_pending_workflow_reparse_with_input(job, pending_receipt):
    """Resume only the immutable waiting receipt, never current queue tokens."""
    if not isinstance(job, dict) or not isinstance(pending_receipt, dict):
        return False
    order_id, job_id = pending_receipt.get("order_id"), pending_receipt.get("job_id")
    attempt, revision = pending_receipt.get("workflow_attempt_id"), pending_receipt.get("workflow_revision")
    output_ref = pending_receipt.get("output_reference")
    if (
        not order_id or job.get("id") != job_id or job.get("order_id") != order_id
        or not attempt or type(revision) is not int or not output_ref
        or get_job_request_mode(job) not in {"ocr_reparse", "llm_reparse"}
        or not isinstance(pending_receipt.get("request_kwargs"), dict)
        or set(pending_receipt["request_kwargs"]) != {"ocr_prompt", "prompt_preset", "ocr_provider", "ocr_model", "llm_assist"}
    ):
        return False
    with workflow_ocr_write_context(attempt, revision, job_id, order_id):
        with session_scope() as session:
            if not _workflow_attempt_write_fence(session, job_id, order_id):
                return False
            current_job = session.get(OcrJob, job_id)
            if (
                current_job is None or current_job.status != "awaiting_output"
                or (current_job.metrics or {}).get("pending_receipt") != pending_receipt
                or current_job.output_reference != output_ref
                or current_job.input_reference != pending_receipt.get("selected_input_reference")
                or not own_pipeline_delivery_matches(current_job, pending_receipt.get("input_reference"), output_ref)
                or not _pending_request_matches(current_job.metrics, pending_receipt)
            ):
                return False
        try:
            payload = _load_pipeline_output_with_retry(output_ref, wait_seconds_override=0)
        except OwnPipelineLineageError as exc:
            result, _error = _persist_ocr_rerun_completion(order_id, job_id, None, error=str(exc))
            return isinstance(result.get("terminal_receipt"), dict)
        if payload is None or _output_is_pending(payload):
            return False
        try:
            result, error = reparse_order(
                order_id, **deepcopy(pending_receipt["request_kwargs"]),
                resume_first_pass_payload=payload, resume_first_pass_output_reference=output_ref,
                selected_document_id=pending_receipt.get("selected_document_id"),
                ocr_job_id=job_id, workflow_attempt_id=attempt, expected_workflow_revision=revision,
            )
            if error is None and is_own_pending_ocr_result(
                result, order_id=order_id, job_id=job_id,
                workflow_attempt_id=attempt, workflow_revision=revision,
            ):
                return False
            if not isinstance((result or {}).get("terminal_receipt"), dict):
                result, error = _persist_ocr_rerun_completion(
                    order_id, job_id, payload,
                    error=error or "llm_reparse_terminal_receipt_missing",
                    output_reference=output_ref,
                )
        except Exception as exc:
            result, error = _persist_ocr_rerun_completion(
                order_id, job_id, payload, error=f"llm_reparse_resume_failed:{exc}",
                output_reference=output_ref,
            )
        receipt = (result or {}).get("terminal_receipt")
        return (
            isinstance(receipt, dict) and receipt.get("job_id") == job_id
            and receipt.get("order_id") == order_id
            and receipt.get("workflow_attempt_id") == attempt
            and receipt.get("workflow_revision") == revision
            and receipt.get("evidence_run_id") == ((result or {}).get("reparse_evidence_run_id") or (result or {}).get("id"))
            and receipt.get("status") in {"done", "failed"}
        )


def reconcile_completed_ocr_job(job_id: str, *, execution_input: dict[str, Any] | None = None) -> bool:
    if not isinstance(execution_input, dict) or execution_input.get("job_id") != job_id:
        return False
    with nonworkflow_execution_context(execution_input):
        try:
            return _reconcile_completed_ocr_job_with_input(job_id)
        except ValueError as exc:
            if not is_selected_pdf_failure(exc):
                raise
            from src.services.ocr_job_service import complete_own_selected_pdf_failure
            return complete_own_selected_pdf_failure(job_id, str(exc)) is not None


def _reconcile_completed_ocr_job_with_input(job_id: str) -> bool:
    captured = current_nonworkflow_execution()
    if isinstance(captured, dict) and captured.get("ingest_ocr_mode") == "hakodate":
        from src.workers.ingest_worker import _recover_captured_ocr_job
        job = get_ocr_job(job_id)
        return _recover_captured_ocr_job(job) if isinstance(job, dict) else False
    normalized_job_id = str(job_id or "").strip()
    if not normalized_job_id:
        return False
    job = get_ocr_job(normalized_job_id)
    if not isinstance(job, dict):
        return False
    output_ref = str(job.get("output_reference") or "").strip()
    if not output_ref:
        return False
    metrics = job.get("metrics")
    metrics = metrics if isinstance(metrics, dict) else {}
    request_mode = get_job_request_mode(job)
    execution_input = current_nonworkflow_execution()
    order_id = execution_input.get("order_id") if execution_input is not None else None
    if not order_id or job.get("order_id") != order_id:
        return False
    if request_mode == "ocr_reparse":
        waiting = metrics.get("pending_receipt")
        if not is_own_pending_ocr_result(
            {"outcome": "pending", "status": job.get("status"), "output_reference": output_ref, "pending_receipt": waiting},
            order_id=order_id, job_id=normalized_job_id, execution_id=execution_input.get("execution_id"),
        ):
            return False
    message_id = _resolve_message_id_for_ocr_job(normalized_job_id, order_id=order_id)
    payload = _load_pipeline_output_with_retry(output_ref, wait_seconds_override=0)
    if not isinstance(payload, dict) or _output_is_pending(payload):
        return False
    if request_mode in {"llm_reparse", "ocr_reparse"} and order_id:
        return _reconcile_finished_llm_reparse(
            order_id,
            job=job,
            output_ref=output_ref,
            payload=payload,
        )
    if request_mode == "ocr_rerun" and order_id:
        return _reconcile_finished_ocr_rerun(order_id)
    receipt = metrics.get("first_pass_terminal_receipt")
    if isinstance(receipt, dict):
        with session_scope() as session:
            if not _workflow_attempt_write_fence(session, normalized_job_id, order_id):
                return False
            current_job = session.get(OcrJob, normalized_job_id)
            return (
                receipt.get("job_id") == normalized_job_id
                and receipt.get("execution_id") == execution_input.get("execution_id")
                and current_job is not None
                and (current_job.metrics or {}).get("first_pass_terminal_receipt") == receipt
                and current_job.status == receipt.get("status")
            )
    application = execution_input.get("first_pass_application")
    if isinstance(application, dict):
        application_payload = parse_ingest_payload(application["payload"])
        attempts = application["ocr_attempts"]
    else:
        captured = execution_input["orders"].get(order_id)
        document = captured.get("document") if isinstance(captured, dict) else None
        if not isinstance(document, dict):
            return False
        application_payload = IngestEmailPayload(
            message_id=document["source_email_id"], pdf_uri=document["storage_uri"],
            received_at=datetime.fromisoformat(document["received_at"]),
            order_id=order_id, order_document_id=document["id"],
            facility_hint=captured["order"].get("facility_code"),
            week_hint=captured["order"].get("week_code"),
            facility_selection=(execution_input.get("ingest_lease") or {}).get("payload", {}).get("facility_selection"),
        )
        attempts = 0
    if application_payload.order_id != order_id:
        raise ValueError("first_pass_registered_input_changed")
    payload_state = _classify_owned_evidence_payload(payload)
    lines = None
    mapping_input = application.get("mapping_input") if isinstance(application, dict) else None
    mapping_error = None if isinstance(mapping_input, dict) else "first_pass_mapping_input_missing"
    if payload_state.get("persistable") and mapping_error is None:
        from src.services.ocr_job_service import own_pipeline_delivery_for_output
        from src.workers.ingest_worker import map_own_ingest_result

        delivery = own_pipeline_delivery_for_output(output_ref)
        from src.services.storage_service import load_selected_pdf_bytes

        start_pdf = processing_start_pdf_receipt()
        pdf_bytes = load_selected_pdf_bytes(start_pdf["storage_uri"], start_pdf)
        try:
            mapped = map_own_ingest_result(application_payload, pdf_bytes, payload, mapping_input)
            lines = mapped["lines"]
            payload = mapped["recognizer_result"]
            if lines is None:
                mapping_error = payload.get("error")
        except OCRPipelineOutputPendingError:
            raise
        except OwnPipelineLineageError:
            raise
        except Exception as exc:
            mapping_error = f"first_pass_mapping_failed:{exc}"
    if not payload_state.get("persistable"):
        lines = None
    applied = create_order_from_ingest(
        application_payload, lines=lines, ocr_attempts=attempts,
        document_status="success" if lines is not None else "error",
        error_message=None if lines is not None else mapping_error or "first_pass_result_not_applied",
        execution_input=execution_input, pipeline_result=payload,
        save_result_cache=True,
        mapping_policy=mapping_input["policy"] if isinstance(mapping_input, dict) else None,
    )
    receipt = applied.get("first_pass_terminal_receipt")
    evidence = applied.get("first_pass_evidence")
    if (
        not isinstance(receipt, dict) or not isinstance(evidence, dict)
        or receipt.get("job_id") != normalized_job_id
        or receipt.get("execution_id") != execution_input["execution_id"]
        or receipt.get("evidence_run_id") != evidence.get("id")
    ):
        raise ValueError("first_pass_terminal_receipt_missing")
    _finalize_async_first_pass_side_effects(
        job_id=normalized_job_id, order_id=order_id, message_id=message_id,
    )
    return True


def _persist_reparse_diagnostics(
    order_id: str, own_payload: dict[str, Any] | None, job_id: str,
    diagnostics: dict[str, Any],
) -> dict[str, Any]:
    if not isinstance(own_payload, dict) or not job_id:
        raise ValueError("reparse_pipeline_result_missing")
    payload = deepcopy(own_payload)
    payload["_reparse_debug"] = deepcopy(diagnostics)
    with _ocr_result_transaction() as session:
        if not _workflow_attempt_write_fence(session, job_id, order_id):
            raise ValueError("reparse_attempt_superseded")
        evidence = persist_ocr_evidence_run(
            order_id, payload, schema_version="v2_reparse_pipeline_diagnostics",
            producer_version="reparse_pipeline_result", status="diagnostic_only",
            source="reparse-pipeline-result", workflow_job_id=job_id,
            refresh_workflow=False, result_disposition="rejected", write_session=session,
        )
        if not isinstance(evidence, dict) or not evidence.get("id"):
            raise ValueError("reparse_evidence_persist_failed")
        receipt = _complete_ocr_rerun_in_session(
            session, order_id, job_id, evidence,
            error=str(diagnostics.get("error") or "reparse_output_rejected"),
            metrics_patch=diagnostics,
        )
    return {
        "ocr_job_id": job_id, "reparse_evidence_run_id": evidence["id"],
        "workflow_attempt_id": _workflow_ocr_attempt_id.get(),
        "workflow_revision": _workflow_ocr_revision.get(), "adopted": False,
        "terminal_receipt": receipt,
    }


def _rejected_reparse_result(
    order_id: str, own_payload: dict[str, Any] | None, job_id: str,
    error: str, diagnostics: dict[str, Any] | None = None,
) -> tuple[dict[str, Any] | None, str]:
    try:
        result = _persist_reparse_diagnostics(
            order_id, own_payload, job_id, {**(diagnostics or {}), "error": error},
        )
        return result, error
    except Exception as exc:  # noqa: BLE001
        return None, f"{error}:{exc}"


def _save_reparse_candidate_as_draft(
    *,
    order_id: str,
    template: dict[str, Any],
    rows: list[list[str]],
    before_digest: str,
    raw_output_override: dict[str, Any] | None = None,
    workflow_job_id: str | None = None,
    review_state: str,
    review_blockers: list[str] | None = None,
    review_warnings: list[str] | None = None,
    diagnostics: dict[str, Any] | None = None,
) -> dict[str, Any]:
    normalized_job_id = str(workflow_job_id or "").strip()
    if not isinstance(raw_output_override, dict) or not normalized_job_id:
        raise ValueError("reparse_pipeline_result_missing")
    candidate_fields = _row_fields_from_template(template)
    candidate_header: list[str] | None = None
    if not candidate_fields:
        raise ValueError("reparse_candidate_template_fields_missing")
    if not candidate_header:
        candidate_header = _sheet_header_from_template(candidate_fields, template)
    sanitized_rows = _sanitize_semantic_sheet_rows(
        rows_payload=rows,
        fields=candidate_fields,
    )
    if not sanitized_rows:
        raise ValueError("reparse_candidate_rows_missing")
    candidate_row_ids = [f"draft-{idx + 1}" for idx in range(len(sanitized_rows))]
    after_digest = _sheet_digest(
        fields=candidate_fields,
        header=candidate_header,
        rows_payload=sanitized_rows,
        row_ids=candidate_row_ids,
    )
    own_payload = deepcopy(raw_output_override)
    own_payload["_reparse_debug"] = deepcopy(diagnostics or {})
    with _ocr_result_transaction() as write_session:
        if not _workflow_attempt_write_fence(write_session, normalized_job_id, order_id):
            raise ValueError("reparse_attempt_superseded")
        evidence = persist_ocr_evidence_run(
            order_id, own_payload,
            schema_version="v2_reparse_pipeline_result",
            producer_version="reparse_pipeline_result",
            status="ready" if _classify_owned_evidence_payload(own_payload).get("persistable") else "diagnostic_only",
            source="reparse-pipeline-result",
            workflow_job_id=normalized_job_id,
            refresh_workflow=False,
            result_disposition="rejected",
            write_session=write_session,
        )
        if not isinstance(evidence, dict) or not evidence.get("id"):
            raise ValueError("reparse_evidence_persist_failed")
        result = _persist_reparse_candidate_review(
            order_id=order_id, candidate_fields=candidate_fields,
            candidate_header=candidate_header, sanitized_rows=sanitized_rows,
            candidate_row_ids=candidate_row_ids, before_digest=before_digest,
            after_digest=after_digest, raw_output_override=raw_output_override,
            normalized_job_id=normalized_job_id, review_state=review_state,
            review_blockers=review_blockers, review_warnings=review_warnings,
            evidence=evidence, write_session=write_session,
        )
        result["terminal_receipt"] = _complete_ocr_rerun_in_session(
            write_session, order_id, normalized_job_id, evidence,
            error=str((diagnostics or {}).get("error") or "reparse_candidate_rejected"),
            metrics_patch=diagnostics or {},
        )
        return result


def _persist_reparse_candidate_review(
    *, order_id: str, candidate_fields: list[str], candidate_header: list[str],
    sanitized_rows: list[list[str]], candidate_row_ids: list[str],
    before_digest: str, after_digest: str, raw_output_override: dict[str, Any],
    normalized_job_id: str, review_state: str,
    review_blockers: list[str] | None, review_warnings: list[str] | None,
    evidence: dict[str, Any], write_session: Any,
) -> dict[str, Any]:
    archived = _append_edited_ocr_revision(
        order_id=order_id,
        ui_mode="sheet",
        fields=candidate_fields,
        header=candidate_header,
        rows_payload=sanitized_rows,
        row_ids=candidate_row_ids,
        before_digest=before_digest or after_digest,
        after_digest=after_digest,
        revision_meta={
            "sheet_save_only": True,
            "sheet_save_mode": "draft_candidate",
            "review_state": str(review_state or "draft_ready").strip() or "draft_ready",
            "review_blockers": [str(item).strip() for item in (review_blockers or []) if str(item).strip()],
            "review_warnings": [str(item).strip() for item in (review_warnings or []) if str(item).strip()],
            "draft_from_reparse_reject": True,
            "adopted": False,
            "base_evidence_run_id": evidence["id"],
            "raw_output_override": raw_output_override,
        },
        workflow_job_id=normalized_job_id,
        write_session=write_session,
    )
    if archived is None:
        raise ValueError("reparse_candidate_revision_persist_failed")
    candidate_draft = draft_sheet_service.persist_sheet_draft(
        order_id=order_id,
        draft_sheet_json={
            "source": "reparse_candidate",
            "fields": candidate_fields,
            "header": candidate_header,
            "rows": sanitized_rows,
            "row_ids": candidate_row_ids,
            "ui_mode": "sheet",
            "base_evidence_run_id": evidence["id"],
            "ocr_revision_id": archived["written_revision"]["revision_id"],
            "_ocr_execution": deepcopy(evidence["payload_json"]["_ocr_execution"]),
        },
        draft_state=str(review_state or "draft_ready").strip() or "draft_ready",
        blockers=[str(item).strip() for item in (review_blockers or []) if str(item).strip()],
        warnings=[str(item).strip() for item in (review_warnings or []) if str(item).strip()],
        edited_by="reparse-reject-candidate",
        base_evidence_run_id=evidence["id"],
        template_version_id=evidence["template_version_id"],
        workflow_job_id=normalized_job_id,
        workflow_attempt_id=_workflow_ocr_attempt_id.get(),
        expected_workflow_revision=_workflow_ocr_revision.get(),
        write_session=write_session,
    )
    if candidate_draft is None:
        raise ValueError("reparse_candidate_draft_persist_failed")
    return {
        "ocr_job_id": normalized_job_id,
        "reparse_evidence_run_id": evidence["id"],
        "workflow_attempt_id": _workflow_ocr_attempt_id.get(),
        "workflow_revision": _workflow_ocr_revision.get(),
        "review_draft": candidate_draft,
        "revision": archived["written_revision"],
        "adopted": False,
    }


def _build_revision_raw_output_override(
    *,
    fields: list[str],
    header: list[str],
    rows: list[list[str]],
    template: dict[str, Any] | None,
    provider: str | None = None,
) -> dict[str, Any]:
    normalized_rows = [list(row) for row in rows if isinstance(row, list)]
    payload: dict[str, Any] = {
        "table_raw": _build_markdown_table_string(header, normalized_rows),
        "rows": [list(row) for row in normalized_rows],
        "table_rows": [list(row) for row in normalized_rows],
    }
    if normalized_rows:
        structured_table = {
            "table_id": "revision_table",
            "page_index": 1,
            "rows": [list(row) for row in normalized_rows],
            "row_count": len(normalized_rows),
            "col_count": max((len(row) for row in normalized_rows), default=len(fields)),
        }
        payload["tables"] = [structured_table]
        payload["pages"] = [{"page_index": 1, "tables": [structured_table]}]
    template_id = ""
    if isinstance(template, dict):
        template_id = str(template.get("id") or template.get("template_id") or "").strip()
        facility_id = str(template.get("facility_id") or "").strip()
        if facility_id:
            payload["facility_id"] = facility_id
    if template_id:
        payload["template_id"] = template_id
    normalized_provider = str(provider or "").strip()
    if normalized_provider:
        payload["provider"] = normalized_provider
    return payload


def _publish_applied_reparse_revision(
    *,
    order_id: str,
    template: dict[str, Any] | None,
    previous_sheet_context: dict[str, Any] | None,
    current_sheet_context: dict[str, Any] | None,
    ocr_rows: list[list[str]] | None,
    raw_output_payload: dict[str, Any] | None = None,
    provider: str | None,
    llm_assist: bool,
    ocr_job_id: str | None = None,
    evidence_run_id: str | None = None,
    warning_reasons: list[str] | None = None,
    write_session: Any = None,
) -> dict[str, Any] | None:
    if not isinstance(template, dict):
        return
    fields = _row_fields_from_template(template)
    if not fields:
        return
    normalized_ocr_rows = _sanitize_semantic_sheet_rows(
        rows_payload=ocr_rows,
        fields=fields,
    )
    if not normalized_ocr_rows:
        return
    header = _sheet_header_from_template(fields, template)
    current_row_ids = [
        str(item).strip()
        for item in ((current_sheet_context or {}).get("row_ids") or [])
        if str(item).strip()
    ]
    if len(current_row_ids) < len(normalized_ocr_rows):
        current_row_ids.extend([f"ocr-row-{idx + 1}" for idx in range(len(current_row_ids), len(normalized_ocr_rows))])

    previous_rows = _sanitize_semantic_sheet_rows(
        rows_payload=(previous_sheet_context or {}).get("rows"),
        fields=fields,
    )
    previous_row_ids = [
        str(item).strip()
        for item in ((previous_sheet_context or {}).get("row_ids") or [])
        if str(item).strip()
    ]
    if len(previous_row_ids) < len(previous_rows):
        previous_row_ids.extend([f"prev-row-{idx + 1}" for idx in range(len(previous_row_ids), len(previous_rows))])
    if not previous_rows:
        previous_rows = [list(row) for row in normalized_ocr_rows]
        previous_row_ids = current_row_ids[: len(normalized_ocr_rows)]

    applied_rows = [list(row) for row in normalized_ocr_rows]
    applied_row_ids = current_row_ids[: len(applied_rows)]
    raw_output_override = _snapshot_raw_ocr_payload(raw_output_payload) if isinstance(raw_output_payload, dict) else {}
    if raw_output_override:
        applied_rows, _projection_stats = _project_payload_display_cells_onto_sheet_row_lists(
            rows=applied_rows,
            fields=fields,
            header=header,
            payload_rows=_extract_sheet_rows_from_payload_uncanonicalized(raw_output_override, template),
            raw_payload=raw_output_override,
            template=template,
        )
    applied_rows, _helper_stats = _canonicalize_block_helper_display_rows(
        rows=applied_rows,
        fields=fields,
        header=header,
    )

    before_digest = _sheet_digest(
        fields=fields,
        header=header,
        rows_payload=previous_rows or applied_rows,
        row_ids=previous_row_ids[: len(previous_rows)] if previous_rows else applied_row_ids[: len(applied_rows)],
    )
    after_digest = _sheet_digest(
        fields=fields,
        header=header,
        rows_payload=applied_rows,
        row_ids=applied_row_ids[: len(applied_rows)],
    )

    return _append_edited_ocr_revision(
        order_id=order_id,
        ui_mode="sheet",
        fields=fields,
        header=header,
        rows_payload=applied_rows,
        row_ids=applied_row_ids[: len(applied_rows)],
        before_digest=before_digest,
        after_digest=after_digest,
        revision_meta={
            "sheet_save_only": False,
            "sheet_save_mode": "pipeline_result",
            "review_state": "awaiting_selection",
            "review_blockers": [],
            "review_warnings": [str(item).strip() for item in (warning_reasons or []) if str(item).strip()],
            "lines_applied": True,
            "adopted": False,
            "base_evidence_run_id": evidence_run_id,
            "llm_assist": bool(llm_assist),
            "provider": str(provider or "").strip() or None,
            "raw_output_override": raw_output_override if raw_output_override else None,
        },
        workflow_job_id=ocr_job_id,
        write_session=write_session,
    )


def _build_reparse_quality_metadata(
    *,
    requested_provider: str | None,
    effective_provider: str | None,
    llm_assist: bool,
    auto_fallback_applied: bool,
    feedback_retry_depth: int,
) -> dict[str, Any]:
    normalized_requested = _normalize_reparse_provider(requested_provider)
    normalized_effective = _normalize_reparse_provider(effective_provider)
    is_llm_reparse = bool(
        llm_assist
        or normalized_requested in {"openai", "gemini"}
        or normalized_effective in {"openai", "gemini"}
    )
    if auto_fallback_applied:
        reparse_origin = "auto_fallback"
    elif llm_assist:
        reparse_origin = "llm_assist"
    elif normalized_requested in {"openai", "gemini"}:
        reparse_origin = "provider_override"
    else:
        reparse_origin = "standard"
    return {
        "request_mode": "llm_reparse" if is_llm_reparse else "ocr_reparse",
        "requested_provider": normalized_requested or None,
        "effective_provider": normalized_effective or None,
        "llm_assist": bool(llm_assist),
        "quality_track": "llm_reparse" if is_llm_reparse else "non_llm_reparse",
        "reparse_origin": reparse_origin,
        "feedback_retry_depth": max(0, int(feedback_retry_depth)),
    }


def _resolve_explicit_reparse_inference_provider(
    *,
    requested_provider: str | None,
    llm_assist: bool,
    template: dict[str, Any],
) -> str | None:
    normalized_requested = _normalize_reparse_provider(requested_provider)
    if normalized_requested in {"openai", "gemini"}:
        return normalized_requested
    if not llm_assist:
        return normalized_requested

    configured = str(
        template.get("main_ocr_provider")
        or _runtime_setting("OCR_MAIN_PROVIDER")
        or ""
    ).strip().lower()
    if configured in {"openai", "gemini"}:
        return configured

    return normalized_requested


def _is_llm_finish_reason_truncated(value: object) -> bool:
    if not isinstance(value, str):
        return False
    token = value.strip().upper().replace("-", "_").replace(" ", "_")
    if token in {"MAX_TOKENS", "MAX_OUTPUT_TOKENS", "MAX_OUTPUT_TOKEN", "LENGTH"}:
        return True
    return token.startswith("MAX_")


def _extract_llm_finish_reason(extracted: object | None) -> str | None:
    if extracted is None:
        return None
    provider_debug = getattr(extracted, "provider_debug", None)
    if not isinstance(provider_debug, dict):
        return None
    finish_reason = provider_debug.get("finish_reason")
    if not isinstance(finish_reason, str):
        return None
    normalized = finish_reason.strip()
    return normalized or None


def _is_truncated_llm_output(extracted: object | None) -> bool:
    if extracted is None:
        return False
    provider_debug = getattr(extracted, "provider_debug", None)
    if not isinstance(provider_debug, dict):
        return False
    if bool(provider_debug.get("recovered_truncated_json")):
        return True
    return _is_llm_finish_reason_truncated(provider_debug.get("finish_reason"))


def _build_reparse_debug_payload(
    *,
    provider: str | None,
    requested_provider: str | None,
    llm_assist: bool,
    rows: list[list[str]],
    lines_count: int,
    before_count: int,
    after_count: int,
    changed: bool | None,
    date_strings: list[str] | None = None,
    extracted: object | None = None,
    parsed_output: dict | None = None,
    error: str | None = None,
    request_prompt: str | None = None,
    normalized_lines: list[dict[str, Any]] | None = None,
    reject_reasons: list[str] | None = None,
    validation_detail: dict[str, Any] | None = None,
    warning_reasons: list[str] | None = None,
    warning_detail: dict[str, Any] | None = None,
    llm_quantity_only_merge: dict[str, Any] | None = None,
    structural_row_projection: dict[str, Any] | None = None,
    llm_cost: dict[str, Any] | None = None,
    llm_audit: dict[str, Any] | None = None,
    pdf_variant_used: str | None = None,
    pdf_variant_fallback_reason: str | None = None,
    quality_metadata: dict[str, Any] | None = None,
) -> dict[str, Any]:
    raw_limit = _debug_text_max_chars()
    payload: dict[str, Any] = {
        "updated_at": datetime.utcnow().isoformat(),
        "provider": provider or None,
        "requested_provider": requested_provider or None,
        "llm_assist": bool(llm_assist),
        "row_count": len(rows or []),
        "line_count": int(lines_count),
        "before_count": int(before_count),
        "after_count": int(after_count),
        "changed": changed if isinstance(changed, bool) else None,
        "error": (error or "").strip() or None,
        "date_strings": [str(item).strip() for item in (date_strings or []) if str(item).strip()][:40],
        "sample_rows": _compact_debug_rows(rows),
        "normalized_lines": _compact_debug_lines(normalized_lines or []),
    }
    prompt_text = _truncate_debug_text(request_prompt, max_chars=raw_limit)
    if prompt_text:
        payload["request_prompt"] = prompt_text
    if isinstance(reject_reasons, list):
        reasons = [str(item).strip() for item in reject_reasons if str(item).strip()]
        if reasons:
            payload["reject_reasons"] = reasons[:20]
    if isinstance(validation_detail, dict) and validation_detail:
        payload["validation_detail"] = validation_detail
    if isinstance(warning_reasons, list):
        reasons = [str(item).strip() for item in warning_reasons if str(item).strip()]
        if reasons:
            payload["warning_reasons"] = reasons[:20]
    if isinstance(warning_detail, dict) and warning_detail:
        payload["warning_detail"] = warning_detail
    if isinstance(llm_quantity_only_merge, dict) and llm_quantity_only_merge:
        payload["llm_quantity_only_merge"] = llm_quantity_only_merge
    if isinstance(structural_row_projection, dict) and structural_row_projection:
        payload["structural_row_projection"] = structural_row_projection
    if isinstance(llm_cost, dict) and llm_cost:
        payload["llm_cost"] = llm_cost
    if isinstance(llm_audit, dict) and llm_audit:
        payload["llm_audit"] = llm_audit
        cluster_fill_decision = _resolve_llm_audit_cluster_fill_decision(llm_audit)
        if cluster_fill_decision:
            payload["order_line_cluster_fill_decision"] = cluster_fill_decision
    if isinstance(pdf_variant_used, str) and pdf_variant_used.strip():
        payload["pdf_variant_used"] = pdf_variant_used.strip()
    if isinstance(pdf_variant_fallback_reason, str) and pdf_variant_fallback_reason.strip():
        payload["pdf_variant_fallback_reason"] = pdf_variant_fallback_reason.strip()
    if isinstance(quality_metadata, dict) and quality_metadata:
        for key, value in quality_metadata.items():
            if value is None:
                continue
            payload[key] = value
    provider_debug = getattr(extracted, "provider_debug", None) if extracted is not None else None
    if isinstance(provider_debug, dict) and provider_debug:
        payload["provider_debug"] = provider_debug

    raw_text: str | None = None
    if extracted is not None:
        raw_text = _truncate_debug_text(getattr(extracted, "raw_text", None), max_chars=raw_limit)
    if raw_text is None and isinstance(parsed_output, dict):
        raw_text = _truncate_debug_text(parsed_output.get("table_raw"), max_chars=raw_limit)
    if raw_text:
        payload["raw_text"] = raw_text
    return payload


def reparse_order(
    order_id: str,
    ocr_prompt: str | None = None,
    prompt_preset: str | None = None,
    ocr_provider: str | None = None,
    ocr_model: str | None = None,
    llm_assist: bool = False,
    auto_fallback_context: dict[str, Any] | None = None,
    evaluator_feedback: dict[str, Any] | None = None,
    feedback_retry_depth: int = 0,
    draft_rows_override: list[list[str]] | None = None,
    draft_rows_label: str | None = None,
    resume_first_pass_payload: dict[str, Any] | None = None,
    resume_first_pass_output_reference: str | None = None,
    selected_document_id: str | None = None,
    workflow_attempt_id: str | None = None,
    expected_workflow_revision: int | None = None,
    ocr_job_id: str | None = None,
    _original_request: dict[str, Any] | None = None,
):
    if (workflow_attempt_id is None) != (expected_workflow_revision is None):
        return None, "workflow_attempt_required"
    if not str(ocr_job_id or "").strip():
        return None, "workflow_job_required"
    execution_input = current_nonworkflow_execution()
    if workflow_attempt_id is None and execution_input is None:
        if resume_first_pass_payload is not None:
            return None, "ocr_execution_input_required"
        try:
            execution_input = _capture_nonworkflow_order_execution(ocr_job_id, order_id, selected_document_id)
        except ValueError as exc:
            return None, str(exc)
    with nonworkflow_execution_context(execution_input), workflow_ocr_write_context(workflow_attempt_id, expected_workflow_revision, ocr_job_id, order_id):
        if execution_input is not None and execution_input.get("selected_pdf_error"):
            return None, execution_input["selected_pdf_error"]
        original_request = deepcopy(_original_request) if _original_request is not None else {
            "ocr_prompt": ocr_prompt, "prompt_preset": prompt_preset,
            "ocr_provider": ocr_provider, "ocr_model": ocr_model, "llm_assist": llm_assist,
        }
        if not capture_own_reparse_request(ocr_job_id, original_request):
            return None, "reparse_original_request_conflict"
        try:
            return _reparse_order_with_attempt(
                order_id,
                ocr_prompt=ocr_prompt,
                prompt_preset=prompt_preset,
                ocr_provider=ocr_provider,
                ocr_model=ocr_model,
                llm_assist=llm_assist,
                auto_fallback_context=auto_fallback_context,
                evaluator_feedback=evaluator_feedback,
                feedback_retry_depth=feedback_retry_depth,
                draft_rows_override=draft_rows_override,
                draft_rows_label=draft_rows_label,
                resume_first_pass_payload=resume_first_pass_payload,
                resume_first_pass_output_reference=resume_first_pass_output_reference,
                selected_document_id=selected_document_id,
                workflow_attempt_id=workflow_attempt_id,
                ocr_job_id=ocr_job_id,
                original_request=original_request,
            )
        except _CanonicalOcrProjectionError as exc:
            _update_reparse_job_progress(
                ocr_job_id, status="failed", processing_stage="inference",
                result_state="hard_failed", error_message=str(exc),
                metrics_patch={"error": str(exc)},
            )
            return None, str(exc)


def _replace_reparsed_lines(session, order, lines):
    """Replace lines inside the fenced result transaction, preserving both quantities."""
    session.execute(delete(OrderLine).where(OrderLine.order_id == order.id))
    for line in lines:
        session.add(
            OrderLine(
                id=line.get("id") or _make_line_id(),
                order_id=order.id,
                line_id=line.get("line_id"),
                date=_parse_date_value(line.get("date")),
                daypart=line.get("daypart"),
                menu_name=line.get("menu_name"),
                diet_type=line.get("diet_type"),
                area_id=line.get("area_id"),
                bag_type=line.get("bag_type"),
                quantity_original=line.get("quantity_original"),
                quantity_corrected=line.get("quantity_corrected"),
                change_note=line.get("change_note"),
            )
        )
    order.lines_updated_at = datetime.utcnow()


def _apply_reparsed_week(session, order, facility_id, week_id, derived_week_id):
    resolved_week_has_menu = bool(week_id and _build_position_menu_entries_safe(week_id, facility_id, session=session))
    update_week_code_to = (
        (_normalize_auto_week_value_for_order(order, week_id) or week_id)
        if week_id and resolved_week_has_menu
        else (
            (_normalize_auto_week_value_for_order(order, derived_week_id) or derived_week_id)
            if derived_week_id and week_id == derived_week_id
            else None
        )
    )
    current_week_code = _normalize_sheet_week_candidate(order.week_code)
    if update_week_code_to:
        _apply_system_managed_order_week_code(order, update_week_code_to)
    elif not current_week_code and week_id:
        _apply_system_managed_order_week_code(order, week_id)


def _reparse_order_with_attempt(
    order_id: str,
    ocr_prompt: str | None = None,
    prompt_preset: str | None = None,
    ocr_provider: str | None = None,
    ocr_model: str | None = None,
    llm_assist: bool = False,
    auto_fallback_context: dict[str, Any] | None = None,
    evaluator_feedback: dict[str, Any] | None = None,
    feedback_retry_depth: int = 0,
    draft_rows_override: list[list[str]] | None = None,
    draft_rows_label: str | None = None,
    resume_first_pass_payload: dict[str, Any] | None = None,
    resume_first_pass_output_reference: str | None = None,
    selected_document_id: str | None = None,
    workflow_attempt_id: str | None = None,
    ocr_job_id: str | None = None,
    original_request: dict[str, Any] | None = None,
):
    selected_document_requested = bool(str(selected_document_id or "").strip())
    before_count = 0
    before_digest = ""
    existing_week_code = None
    existing_lines_updated_at: datetime | None = None
    existing_template_version_id: str | None = None
    existing_document_uri: str | None = None
    facility_week_hint: str | None = None
    global_week_hint: str | None = None
    existing_line_anchors: list[dict[str, Any]] = []
    previous_current_sheet_context: dict[str, Any] | None = None
    with session_scope() as session:
        order = session.get(Order, order_id)
        if not order:
            return None, "order_not_found"
        if not order.facility_code:
            return None, "facility_missing"
        if not order.document_uri:
            return None, "document_missing"
        facility_id = order.facility_code
        document_uri, selected_document_metadata = _captured_order_document_selection(
            session,
            order,
            selected_document_id,
        )
        if selected_document_metadata.get("error"):
            return None, str(selected_document_metadata["error"])
        if not document_uri:
            return None, "document_missing"
        existing_document_uri = str(document_uri or "").strip() or None
        from pandas import Timestamp
        received_at = order.received_at or Timestamp.utcnow()
        message_id = order.message_id
        existing_week_code = order.week_code
        existing_lines_updated_at = order.lines_updated_at
        existing_template_version_id = str(order.template_version_id or "").strip() or None
        captured_read_input = _captured_reparse_read_input(order_id, write_session=session)
        if captured_read_input is None:
            return None, "reparse_start_input_missing"
        existing_week_code = require_explicit_ingest_week(captured_read_input["order"].get("week_code"))
        captured_received_at = captured_read_input["order"].get("received_at")
        if not captured_received_at:
            return None, "reparse_start_input_missing"
        received_at = datetime.fromisoformat(captured_received_at)
        existing_lines = [
            OrderLine(**{**values, "date": _parse_date_value(values.get("date"))})
            for values in captured_read_input.get("lines", [])
        ]
        before_count = len(existing_lines)
        before_digest = _line_digest(
            [
                {
                    "date": line.date.isoformat() if line.date else None,
                    "daypart": line.daypart,
                    "menu_name": line.menu_name,
                    "diet_type": line.diet_type,
                    "area_id": line.area_id,
                    "bag_type": line.bag_type,
                    "quantity_original": line.quantity_original,
                    "quantity_corrected": line.quantity_corrected,
                    "change_note": line.change_note,
                }
                for line in existing_lines
            ]
        )
        existing_line_anchors = [
            {
                "date": line.date,
                "daypart": line.daypart,
                "menu_name": line.menu_name,
            }
            for line in existing_lines
        ]
    captured_draft = captured_read_input.get("draft")
    previous_current_sheet_context = deepcopy(captured_draft.get("draft_sheet_json")) if isinstance(captured_draft, dict) else None
    existing_anchor_dates = _collect_line_dates_for_position_scope(existing_line_anchors)
    stable_existing_anchor_scope = len(existing_anchor_dates) >= 2

    configured_input = captured_read_input.get("configured_input")
    if not isinstance(configured_input, dict):
        return None, "reparse_configured_input_missing"
    facility_config = deepcopy(configured_input["facility"])
    policy = deepcopy(configured_input["policy"])
    template = facility_config["fax_template"]
    template_to_use = dict(template)
    try:
        requested_provider = _normalize_reparse_provider(ocr_provider)
    except RemovedOcrProviderError as exc:
        return None, str(exc)
    inference_provider = _resolve_explicit_reparse_inference_provider(
        requested_provider=requested_provider,
        llm_assist=bool(llm_assist),
        template=template_to_use,
    )
    if inference_provider:
        template_to_use["main_ocr_provider"] = inference_provider
        template_to_use["_force_main_ocr_provider"] = inference_provider
        if inference_provider == "openai":
            template_to_use["openai_ocr_enabled"] = True
        elif inference_provider == "gemini":
            template_to_use["gemini_ocr_enabled"] = True
    if isinstance(ocr_model, str) and ocr_model.strip():
        if inference_provider == "openai":
            template_to_use["openai_ocr_model"] = ocr_model.strip()
        elif inference_provider == "gemini":
            template_to_use["gemini_ocr_model"] = ocr_model.strip()
    main_provider = str(
        inference_provider
        or _runtime_setting("OCR_MAIN_PROVIDER")
        or template_to_use.get("main_ocr_provider")
        or "pipeline"
    ).lower()
    auto_fallback_applied = isinstance(auto_fallback_context, dict) and bool(auto_fallback_context)
    auto_fallback_from_provider = (
        str(auto_fallback_context.get("from_provider") or "").strip().lower()
        if auto_fallback_applied
        else None
    )
    auto_fallback_reason = (
        str(auto_fallback_context.get("reason") or "").strip() or None
        if auto_fallback_applied
        else None
    )
    reparse_request_metadata = _build_reparse_request_metadata(
        ocr_prompt=ocr_prompt,
        prompt_preset=prompt_preset,
        requested_provider=requested_provider,
        ocr_model=ocr_model,
        llm_assist=bool(llm_assist),
    )

    def _current_reparse_quality_metadata() -> dict[str, Any]:
        return {
            **_build_reparse_quality_metadata(
                requested_provider=requested_provider,
                effective_provider=main_provider,
                llm_assist=bool(llm_assist),
                auto_fallback_applied=bool(auto_fallback_applied),
                feedback_retry_depth=feedback_retry_depth,
            ),
            **reparse_request_metadata,
            **selected_document_metadata,
        }

    llm_full_table_requested = bool(
        llm_assist and (inference_provider in {"openai", "gemini"} or main_provider in {"openai", "gemini"})
    )
    llm_quantity_only_requested = bool(
        (not llm_full_table_requested)
        and (
            llm_assist
            or inference_provider in {"openai", "gemini"}
            or main_provider in {"openai", "gemini"}
        )
    )
    requires_first_pass_context = bool(
        llm_assist
        or inference_provider in {"openai", "gemini"}
        or (ocr_prompt and main_provider in {"openai", "gemini"})
    )
    if llm_quantity_only_requested:
        template_to_use["llm_quantity_only_mode"] = True
    if llm_assist or inference_provider in {"openai", "gemini"} or main_provider in {"openai", "gemini"}:
        template_to_use["openai_ocr_fallback_provider"] = "none"
        template_to_use["gemini_ocr_fallback_provider"] = "none"
    existing_first_pass_payload = None
    if resume_first_pass_payload is not None:
        existing_first_pass_payload, own_input_error = _resolve_own_resume_first_pass(
            order_id, ocr_job_id, resume_first_pass_payload, template_to_use,
            output_reference=resume_first_pass_output_reference,
            selected_input_reference=document_uri if selected_document_requested else None,
        )
        if own_input_error:
            return _rejected_reparse_result(order_id, resume_first_pass_payload, ocr_job_id, own_input_error)
    elif requires_first_pass_context and not selected_document_requested:
        existing_first_pass_payload, selected_input_error = _load_existing_first_pass_payload_for_reparse(
            order_id,
            template=template_to_use,
        )
        if selected_input_error:
            return None, selected_input_error
    reused_first_pass_payload = isinstance(existing_first_pass_payload, dict)

    document_uri = existing_document_uri
    if not document_uri:
        return None, "document_missing"
    from src.services.storage_service import load_selected_pdf_bytes

    pdf_bytes = load_selected_pdf_bytes(document_uri)
    llm_input_pdf_bytes = pdf_bytes
    llm_input_pdf_meta: dict[str, Any] = {
        "requested": "raw",
        "used": "raw",
        "fallback_reason": None,
    }
    normalized_ocr_job_id = str(ocr_job_id or "").strip()
    ocr_job_id = normalized_ocr_job_id
    workflow_template_version_id = existing_template_version_id
    with session_scope() as session:
        if not _workflow_attempt_write_fence(session, ocr_job_id, order_id):
            return None, "workflow_attempt_superseded"
    if _workflow_ocr_attempt_id.get() is None:
        job_updates: dict[str, Any] = {
            "status": "running",
            "error_message": None,
            "template_id": None,
            "input_reference": document_uri,
            "order_id": order_id,
            "template_version_id": workflow_template_version_id,
            # Always cut the stale first-pass artifact off the shared reparse job row.
            "output_reference": (
                str(resume_first_pass_output_reference or "").strip() or None
                if reused_first_pass_payload
                else None
            ),
            # Keep explicit reparse identity on the job row so read paths cannot
            # misclassify the active attempt as a normal first-pass job.
            "metrics": {
                **_current_reparse_quality_metadata(),
                "status": "running",
                "processing_stage": "queued",
                "result_state": "processing",
                "confirmed_lines_retained": bool(before_count > 0),
            },
        }
        update_job(ocr_job_id, **job_updates)
    preferred_template_id, preferred_template_ids = _resolve_preferred_template_ids(facility_config)
    fresh_llm_first_pass_required = bool(
        not reused_first_pass_payload
        and (
            llm_assist
            or inference_provider in {"openai", "gemini"}
            or main_provider in {"openai", "gemini"}
        )
    )
    pipeline_output_ref: str | None = None
    pipeline_output_payload: dict | None = existing_first_pass_payload if reused_first_pass_payload else None
    current_pipeline_result = bool(
        resume_first_pass_payload is not None
        and pipeline_output_payload.get("engine") == "yomitoku"
    )
    if reused_first_pass_payload:
        logger.info("Reparse reusing cached first-pass OCR payload order_id={}", order_id)
        if resume_first_pass_output_reference:
            _update_ocr_execution_job(
                ocr_job_id,
                output_reference=str(resume_first_pass_output_reference).strip() or None,
                input_reference=document_uri,
                error_message=None,
            )
        _update_reparse_job_progress(
            ocr_job_id,
            status="running",
            processing_stage="first_pass_reused",
            result_state="processing",
            error_message=None,
            metrics_patch={
                "reused_first_pass": True,
                "pipeline_run_skipped": True,
                **_current_reparse_quality_metadata(),
            },
        )
    else:
        _update_reparse_job_progress(
            ocr_job_id,
            status="running",
            processing_stage="ocr_pipeline",
            result_state="processing",
            error_message=None,
        )
        if fresh_llm_first_pass_required or main_provider == "pipeline":
            try:
                pipeline_output_payload = _run_reparse_with_heartbeat(
                    ocr_job_id,
                    processing_stage="ocr_pipeline",
                    result_state="processing",
                    metrics_patch={
                        "confirmed_lines_retained": bool(before_count > 0),
                        **_current_reparse_quality_metadata(),
                    },
                    func=lambda: run_ocr_pipeline(
                        pdf_bytes=pdf_bytes,
                        job_id=ocr_job_id,
                        facility_id=facility_id,
                        input_reference=document_uri,
                        preferred_template_id=preferred_template_id,
                        preferred_template_ids=preferred_template_ids,
                        force_upload=True,
                        wait_for_output=True,
                    ),
                )
                if isinstance(pipeline_output_payload, dict):
                    current_pipeline_result = True
                    pipeline_output_ref = str(pipeline_output_payload.get("output_reference") or "").strip() or None
                    _update_ocr_execution_job(
                        ocr_job_id,
                        status="running",
                        template_id=pipeline_output_payload.get("template_id"),
                        output_reference=pipeline_output_ref,
                        error_message=None,
                    )
            except OCRPipelineOutputPendingError as exc:
                pipeline_output_ref = str(exc.output_reference or "").strip() or None
                pending_result = _mark_reparse_job_awaiting_output(
                    ocr_job_id,
                    input_reference=exc.input_reference,
                    output_reference=pipeline_output_ref,
                    metrics_patch={
                        "confirmed_lines_retained": bool(before_count > 0),
                        "preferred_template_id": preferred_template_id,
                        "preferred_template_ids": preferred_template_ids,
                        "first_pass_wait_seconds": float(exc.timeout_seconds),
                        "reused_first_pass": False,
                        "pipeline_run_skipped": False,
                        **_current_reparse_quality_metadata(),
                    },
                    recovery_delay_seconds=float(exc.timeout_seconds),
                )
                return (pending_result, None) if pending_result is not None else (None, "ocr_pending_write_rejected")
        else:
            pipeline_output_ref = _run_roi_ocr_pipeline(
                job_id=ocr_job_id,
                pdf_bytes=pdf_bytes,
                facility_id=facility_id,
                input_reference=document_uri,
                preferred_template_id=preferred_template_id,
                preferred_template_ids=preferred_template_ids,
            )
    pipeline_rows_for_rescue: list[list[str]] = []
    pipeline_anchor_dates: set[date] = set()
    position_entries_for_existing_week: list[dict] = []
    expected_weekly_row_count = 0
    llm_reparse_baseline: dict[str, Any] | None = None
    llm_pre_inference_audit: dict[str, Any] | None = None
    resolved_draft_rows_override = [list(row) for row in (draft_rows_override or []) if isinstance(row, list)]
    resolved_draft_rows_label = draft_rows_label
    if existing_week_code:
        if stable_existing_anchor_scope:
            position_entries_for_existing_week = _build_position_entries_for_lines(
                week_id=existing_week_code,
                lines=existing_line_anchors,
                facility_id=facility_id,
            )
        if not position_entries_for_existing_week:
            position_entries_for_existing_week = _build_position_menu_entries_safe(existing_week_code, facility_id)
        expected_weekly_row_count = len(position_entries_for_existing_week)
    if requires_first_pass_context:
        llm_wait_seconds: float | None = None
        if not isinstance(pipeline_output_payload, dict):
            if llm_assist:
                try:
                    llm_wait_seconds = float(
                        _runtime_setting("OCR_REPARSE_LLM_FIRST_PASS_WAIT_SECONDS", _runtime_setting("OCR_PIPELINE_TIMEOUT_SECONDS", "600"))
                    )
                except ValueError:
                    llm_wait_seconds = 600.0
            pipeline_output_payload = _load_pipeline_output_with_retry(
                pipeline_output_ref,
                wait_seconds_override=llm_wait_seconds,
            )
        if not _payload_has_first_pass_ocr_content(pipeline_output_payload):
            if fresh_llm_first_pass_required and pipeline_output_ref and (
                pipeline_output_payload is None or _output_is_pending(pipeline_output_payload)
            ):
                wait_seconds_value = llm_wait_seconds if llm_wait_seconds is not None else _read_reparse_output_recovery_grace_seconds()
                pending_result = _mark_reparse_job_awaiting_output(
                    ocr_job_id,
                    input_reference=document_uri,
                    output_reference=pipeline_output_ref,
                    metrics_patch={
                        "first_pass_wait_seconds": wait_seconds_value,
                        "preferred_template_id": preferred_template_id,
                        "preferred_template_ids": preferred_template_ids,
                        "reused_first_pass": False,
                        "pipeline_run_skipped": False,
                        "confirmed_lines_retained": bool(before_count > 0),
                        **_current_reparse_quality_metadata(),
                    },
                    recovery_delay_seconds=wait_seconds_value,
                )
                return (pending_result, None) if pending_result is not None else (None, "ocr_pending_write_rejected")
        if not _payload_has_first_pass_ocr_content(pipeline_output_payload):
            _update_reparse_job_progress(
                ocr_job_id,
                status="failed",
                processing_stage="first_pass_missing",
                result_state="hard_failed",
                error_message="first_pass_ocr_missing",
                metrics_patch={
                    "error": "first_pass_ocr_missing",
                    "reused_first_pass": bool(reused_first_pass_payload),
                    "pipeline_run_skipped": bool(reused_first_pass_payload),
                    "confirmed_lines_retained": bool(before_count > 0),
                    **_current_reparse_quality_metadata(),
                },
            )
            try:
                rejected_result = _persist_reparse_diagnostics(
                    order_id, pipeline_output_payload, ocr_job_id,
                    {"error": "first_pass_ocr_missing"},
                )
            except Exception as exc:  # noqa: BLE001
                return None, str(exc)
            return rejected_result, "first_pass_ocr_missing"
        if isinstance(pipeline_output_payload, dict):
            pipeline_rows_for_rescue = _extract_first_pass_rows_from_payload(
                pipeline_output_payload,
                template_to_use,
            )
            if not pipeline_rows_for_rescue:
                pipeline_rows_for_rescue = _extract_sheet_rows_from_payload(
                    pipeline_output_payload,
                    template_to_use,
                )
            pipeline_anchor_dates = {
                item
                for item in _collect_sheet_dates_from_payload(pipeline_output_payload, received_at, template_to_use, explicit_week=require_explicit_ingest_week(existing_week_code))
                if isinstance(item, date)
            }
            if position_entries_for_existing_week and not stable_existing_anchor_scope:
                payload_dates = set(pipeline_anchor_dates)
                if payload_dates:
                    scoped_entries = _filter_position_menu_entries_by_dates(
                        position_entries_for_existing_week,
                        payload_dates,
                        min_anchor_dates=1,
                    )
                    if scoped_entries:
                        expected_weekly_row_count = len(scoped_entries)
            expected_weekly_row_count = _resolve_llm_expected_row_count(
                menu_expected_row_count=expected_weekly_row_count,
                pipeline_rows=pipeline_rows_for_rescue,
                anchor_date_count=len(pipeline_anchor_dates),
            )
        llm_reparse_baseline = _resolve_reparse_llm_baseline(
            order_id=order_id,
            template=template_to_use,
            fallback_payload=pipeline_output_payload,
        )
        if llm_full_table_requested:
            baseline_fields, _baseline_header, baseline_rows, _baseline_row_ids, _baseline_source = (
                _resolve_reparse_current_sheet_baseline_rows(llm_reparse_baseline)
            )
            if not baseline_fields or not baseline_rows:
                _update_reparse_job_progress(
                    ocr_job_id,
                    status="failed",
                    processing_stage="baseline_missing",
                    result_state="hard_failed",
                    error_message="llm_full_table_baseline_missing",
                    metrics_patch={
                        "error": "llm_full_table_baseline_missing",
                        "reused_first_pass": bool(reused_first_pass_payload),
                        "pipeline_run_skipped": bool(reused_first_pass_payload),
                        "confirmed_lines_retained": bool(before_count > 0),
                        **_current_reparse_quality_metadata(),
                    },
                )
                return _rejected_reparse_result(
                    order_id, pipeline_output_payload, ocr_job_id, "llm_full_table_baseline_missing",
                )
            template_to_use["llm_full_table_mode"] = True
            template_to_use["llm_full_table_expected_row_count"] = len(baseline_rows)
            template_to_use.pop("llm_quantity_only_mode", None)
        llm_pdf_payload = (
            pipeline_output_payload
            if isinstance(pipeline_output_payload, dict)
            else None
        )
        llm_input_pdf_bytes, llm_input_pdf_meta = _resolve_reparse_llm_pdf_bytes(
            document_uri=document_uri,
            payload=llm_pdf_payload if isinstance(llm_pdf_payload, dict) else None,
            original_pdf_bytes=pdf_bytes,
        )
        effective_provider = inference_provider or main_provider
        if effective_provider in {"openai", "gemini"}:
            baseline_reference_fields, baseline_reference_rows, _, _ = _resolve_reparse_baseline_rows_for_structure(
                llm_reparse_baseline
            )
            audit_reference_rows = baseline_reference_rows or [
                list(row) for row in pipeline_rows_for_rescue if isinstance(row, list)
            ]
            audit_expected_row_count = _resolve_llm_expected_row_count(
                menu_expected_row_count=expected_weekly_row_count,
                pipeline_rows=pipeline_rows_for_rescue,
                observed_rows=baseline_reference_rows,
                anchor_date_count=len(pipeline_anchor_dates),
            )
            if pipeline_rows_for_rescue:
                llm_pre_inference_audit = _build_deterministic_llm_reparse_feedback(
                    candidate_rows=[list(row) for row in pipeline_rows_for_rescue if isinstance(row, list)],
                    template=template_to_use,
                    baseline_fields=baseline_reference_fields,
                    baseline_rows=baseline_reference_rows,
                    reference_rows=audit_reference_rows,
                    expected_row_count=audit_expected_row_count,
                )
            if ocr_prompt and ocr_prompt.strip():
                if effective_provider == "openai":
                    template_to_use["openai_ocr_user_prompt"] = ocr_prompt.strip()
                else:
                    template_to_use["gemini_ocr_user_prompt"] = ocr_prompt.strip()
            assist_prompt = _build_llm_assist_prompt(
                provider=effective_provider,
                template=template_to_use,
                pipeline_output=pipeline_output_payload,
                llm_assist=llm_assist,
                prompt_preset=prompt_preset,
                failure_context=auto_fallback_context,
                baseline=llm_reparse_baseline,
                evaluator_feedback=(
                    evaluator_feedback
                    if isinstance(evaluator_feedback, dict) and evaluator_feedback
                    else llm_pre_inference_audit
                ),
                draft_rows_override=resolved_draft_rows_override,
                draft_rows_label=resolved_draft_rows_label,
                first_pass_rows_override=[list(row) for row in pipeline_rows_for_rescue if isinstance(row, list)],
            )
            if assist_prompt:
                if effective_provider == "openai":
                    template_to_use["openai_ocr_prompt"] = assist_prompt
                    template_to_use["openai_ocr_enabled"] = True
                else:
                    template_to_use["gemini_ocr_prompt"] = assist_prompt
                    template_to_use["gemini_ocr_enabled"] = True
    effective_prompt = _resolve_reparse_prompt_text(
        provider=main_provider,
        template=template_to_use,
        user_prompt=ocr_prompt,
    )
    date_strings = []
    rows = []
    tokens = []
    grid = None
    extracted_data = None
    main_ocr_error: str | None = None
    llm_finish_reason: str | None = None
    llm_truncated_output = False
    llm_rows_replaced_with_pipeline = False
    llm_quantity_only_active = False
    llm_full_table_active = bool(template_to_use.get("llm_full_table_mode"))
    llm_full_table_merge_stats: dict[str, Any] | None = None
    preparse_validation_error: str | None = None
    preparse_validation_detail: dict[str, Any] | None = None
    llm_quantity_only_merge_stats: dict[str, int] = {}
    reparse_quality_error: str | None = None
    reparse_quality_detail: dict[str, Any] | None = None
    llm_repair_pass_applied = False
    llm_repair_pass_reason: str | None = None
    llm_repair_pass_error: str | None = None
    llm_primary_model: str | None = None
    llm_repair_pass_model: str | None = None
    llm_feedback_second_pass_applied = False
    llm_feedback_second_pass_error: str | None = None
    reparse_cost_info: dict[str, Any] | None = None
    llm_audit_result: dict[str, Any] | None = None
    llm_second_pass_audit: dict[str, Any] | None = None
    blank_anchor_realign: dict[str, Any] | None = None
    structural_row_projection: dict[str, Any] | None = None
    quantity_sanitize_stats: dict[str, int] | None = None

    try:
        _update_reparse_job_progress(
            ocr_job_id,
            status="running",
            processing_stage="inference",
            result_state="processing",
            metrics_patch=_current_reparse_quality_metadata(),
        )
        extracted = _run_reparse_with_heartbeat(
            ocr_job_id,
            processing_stage="inference",
            result_state="processing",
            metrics_patch=_current_reparse_quality_metadata(),
            func=lambda: extract_fax_data(
                llm_input_pdf_bytes if main_provider in {"openai", "gemini"} else pdf_bytes,
                template_to_use,
                facility_id=facility_id,
                preferred_template_id=preferred_template_id,
                own_pipeline_payload=pipeline_output_payload if current_pipeline_result else None,
            ),
        )
        if extracted.own_pipeline_payload is not None:
            pipeline_output_payload = extracted.own_pipeline_payload
            pipeline_output_ref = pipeline_output_payload.get("output_reference")
            current_pipeline_result = True
            extracted.table_rows = _extract_sheet_rows_from_payload_uncanonicalized(
                pipeline_output_payload, template_to_use,
            )
        extracted_data = extracted
        actual_provider = str(extracted.ocr_provider or "").strip().lower()
        if llm_assist and actual_provider.endswith("_fallback_pipeline"):
            _update_reparse_job_progress(
                ocr_job_id,
                status="failed",
                processing_stage="inference",
                result_state="hard_failed",
                error_message="llm_provider_fallback_pipeline",
                metrics_patch={
                    "error": "llm_provider_fallback_pipeline",
                    "actual_provider": actual_provider,
                    "requested_provider": requested_provider or None,
                    "reused_first_pass": bool(reused_first_pass_payload),
                    "pipeline_run_skipped": bool(reused_first_pass_payload),
                    "confirmed_lines_retained": bool(before_count > 0),
                    **_current_reparse_quality_metadata(),
                },
            )
            return _rejected_reparse_result(
                order_id, pipeline_output_payload, ocr_job_id, "llm_provider_fallback_pipeline",
                {"actual_provider": actual_provider, "rows": deepcopy(extracted.table_rows)},
            )
        if extracted.ocr_provider:
            main_provider = extracted.ocr_provider
            effective_prompt = _resolve_reparse_prompt_text(
                provider=main_provider,
                template=template_to_use,
                user_prompt=ocr_prompt,
            )
        strict_llm_quantity = bool(
            llm_assist
            or inference_provider in {"openai", "gemini"}
            or main_provider in {"openai", "gemini"}
        )
        reparse_quantity_rules = _build_reparse_quantity_rules(
            policy.get("quantity_rules", {}),
            strict_llm_quantity=strict_llm_quantity,
        )
        date_strings = extracted.date_strings or []
        rows = extracted.table_rows or []
        tokens = extracted.tokens or []
        grid = extracted.grid
        provider_debug = extracted.provider_debug if isinstance(extracted.provider_debug, dict) else {}
        llm_primary_model = str(provider_debug.get("model") or "").strip() or None
        rows_for_quantity_quality = [list(row) for row in rows if isinstance(row, list)]
        if not llm_primary_model and main_provider in {"openai", "gemini"}:
            resolved_model = _resolve_provider_model_name(
                provider=main_provider,
                template=template_to_use,
            )
            llm_primary_model = resolved_model or None
        llm_quantity_only_active = bool(provider_debug.get("quantity_only_mode"))
        if not llm_quantity_only_active:
            llm_quantity_only_active = _rows_look_like_quantity_only(
                rows=[list(row) for row in rows if isinstance(row, list)],
                template=template_to_use,
                rows_are_body_only=bool(provider_debug.get("quantity_only_mode")),
            )
        if llm_full_table_active:
            llm_quantity_only_active = False
        if llm_quantity_only_active:
            provider_debug["quantity_only_mode"] = True
            extracted.provider_debug = provider_debug
        merge_with_pipeline_enabled = _read_reparse_bool_env(
            "OCR_REPARSE_ENABLE_PIPELINE_QUANTITY_MERGE",
            False,
        )
        if llm_quantity_only_active and pipeline_rows_for_rescue and merge_with_pipeline_enabled:
            merged_rows, merge_stats = _merge_llm_quantity_only_rows_with_pipeline(
                llm_rows=[list(row) for row in rows if isinstance(row, list)],
                pipeline_rows=[list(row) for row in pipeline_rows_for_rescue if isinstance(row, list)],
                template=template_to_use,
            )
            if merge_stats.get("quantity_cells_updated", 0) > 0:
                rows = merged_rows
                llm_quantity_only_merge_stats = merge_stats
                provider_debug["quantity_only_merge"] = merge_stats
                extracted.provider_debug = provider_debug
        elif llm_quantity_only_active and pipeline_rows_for_rescue and not merge_with_pipeline_enabled:
            provider_debug["quantity_only_merge_disabled"] = True
            extracted.provider_debug = provider_debug
        if llm_quantity_only_active and pipeline_rows_for_rescue and isinstance(llm_reparse_baseline, dict):
            rows_for_quantity_quality = [list(row) for row in rows if isinstance(row, list)]
            baseline_fields, baseline_structure_rows, _, _ = _resolve_reparse_baseline_rows_for_structure(
                llm_reparse_baseline
            )
            realigned_rows, blank_anchor_realign = _realign_quantity_only_rows_to_structural_blank_anchors(
                rows=[list(row) for row in rows if isinstance(row, list)],
                template=template_to_use,
                structural_fields=baseline_fields,
                structural_rows=baseline_structure_rows,
                reference_rows=[list(row) for row in pipeline_rows_for_rescue if isinstance(row, list)],
                reference_fields=_row_fields_from_template(template_to_use) or baseline_fields,
            )
            if isinstance(blank_anchor_realign, dict) and blank_anchor_realign:
                rows = realigned_rows
                provider_debug["blank_anchor_realign"] = blank_anchor_realign
                extracted.provider_debug = provider_debug
            should_project_rows = _should_project_quantity_rows_to_structural_rows(
                rows=[list(row) for row in rows if isinstance(row, list)],
                structural_rows=baseline_structure_rows,
                template=template_to_use,
            )
            if should_project_rows:
                projected_rows, projected_stats = _project_quantity_only_rows_onto_structural_rows(
                    rows=[list(row) for row in rows if isinstance(row, list)],
                    template=template_to_use,
                    structural_fields=baseline_fields,
                    structural_rows=baseline_structure_rows,
                )
                if isinstance(projected_stats, dict) and projected_stats:
                    rows = projected_rows
                    structural_row_projection = projected_stats
                    provider_debug["structural_row_projection"] = projected_stats
                    extracted.provider_debug = provider_debug
        llm_finish_reason = _extract_llm_finish_reason(extracted)
        llm_truncated_output = (
            main_provider in {"openai", "gemini"} and _is_truncated_llm_output(extracted)
        )
        if llm_truncated_output:
            reason = llm_finish_reason or "truncated_output"
            main_ocr_error = f"{main_provider}_output_truncated:{reason}"
            if llm_full_table_active:
                provider_debug = extracted.provider_debug if isinstance(extracted.provider_debug, dict) else {}
                provider_debug = dict(provider_debug)
                provider_debug["truncated_output_blocked"] = True
                provider_debug["truncated_output_reason"] = reason
                extracted.provider_debug = provider_debug
                preparse_validation_error = "llm_full_table_truncated_output"
                preparse_validation_detail = {
                    "finish_reason": reason,
                    "row_count": len(rows),
                    "expected_row_count": expected_weekly_row_count,
                }
            elif pipeline_rows_for_rescue:
                logger.warning(
                    "Discarding truncated LLM OCR rows and using pipeline rows provider={} reason={} llm_rows={} pipeline_rows={}",
                    main_provider,
                    reason,
                    len(rows),
                    len(pipeline_rows_for_rescue),
                )
                rows = pipeline_rows_for_rescue
                tokens = []
                llm_rows_replaced_with_pipeline = True
            else:
                rows = []
                tokens = []
        if (
            main_provider in {"openai", "gemini"}
            and not llm_rows_replaced_with_pipeline
            and expected_weekly_row_count > 0
            and len(rows) < expected_weekly_row_count
            and len(pipeline_rows_for_rescue) >= expected_weekly_row_count
            and not (
                llm_quantity_only_active
                and bool(reparse_quantity_rules.get("allow_blank_structure_rows"))
            )
        ):
            main_ocr_error = (
                f"{main_provider}_row_shortfall:{len(rows)}/{expected_weekly_row_count}"
            )
            if llm_full_table_active:
                logger.warning(
                    "Retaining LLM full-table OCR row shortfall provider={} llm_rows={} expected_rows={} returned rows stay baseline-bounded",
                    main_provider,
                    len(rows),
                    expected_weekly_row_count,
                )
                provider_debug = (
                    extracted.provider_debug if isinstance(extracted.provider_debug, dict) else {}
                )
                provider_debug = dict(provider_debug)
                provider_debug["row_shortfall_retained"] = True
                provider_debug["row_shortfall_expected"] = expected_weekly_row_count
                provider_debug["row_shortfall_actual"] = len(rows)
                extracted.provider_debug = provider_debug
            else:
                logger.warning(
                    "LLM OCR row count shortfall; using pipeline rows provider={} llm_rows={} expected_rows={} pipeline_rows={}",
                    main_provider,
                    len(rows),
                    expected_weekly_row_count,
                    len(pipeline_rows_for_rescue),
                )
                rows = pipeline_rows_for_rescue
                tokens = []
                llm_rows_replaced_with_pipeline = True

        if (
            main_provider in {"openai", "gemini"}
            and llm_quantity_only_active
            and not llm_rows_replaced_with_pipeline
        ):
            expected_weekly_row_count = _resolve_llm_expected_row_count(
                menu_expected_row_count=expected_weekly_row_count,
                pipeline_rows=pipeline_rows_for_rescue,
                anchor_date_count=len(pipeline_anchor_dates),
            )
            quality_error, quality_detail = _evaluate_quantity_only_rows_quality(
                rows=rows_for_quantity_quality,
                template=template_to_use,
                expected_row_count=expected_weekly_row_count,
                reference_rows=pipeline_rows_for_rescue,
            )
            reparse_quality_error = quality_error
            reparse_quality_detail = quality_detail

            repair_enabled = str(
                _runtime_setting("OCR_REPARSE_ENABLE_REPAIR_PASS", "1")
            ).strip().lower() not in {"0", "false", "no", "off"}
            if repair_enabled and reparse_quality_error in {"sheet_row_coverage_low", "sheet_row_overfill", "sheet_column_anomaly"}:
                repair_template = dict(template_to_use)
                target_repair_model = _resolve_provider_model_name(
                    provider=main_provider,
                    template=repair_template,
                )
                use_pro_repair, pro_repair_model = _should_use_gemini_pro_repair_pass(
                    provider=main_provider,
                    template=repair_template,
                    quality_error=reparse_quality_error,
                )
                if use_pro_repair:
                    repair_template["gemini_ocr_model"] = pro_repair_model
                    target_repair_model = pro_repair_model
                llm_repair_pass_model = str(target_repair_model or "").strip() or None
                baseline_fields, baseline_structure_rows, _, _ = _resolve_reparse_baseline_rows_for_structure(
                    llm_reparse_baseline
                )
                repair_system_prompt, repair_user_prompt = _build_quantity_only_repair_prompts(
                    provider=main_provider,
                    template=repair_template,
                    current_rows=[list(row) for row in rows if isinstance(row, list)],
                    baseline_rows=baseline_structure_rows,
                    baseline_fields=baseline_fields,
                    structural_rows=baseline_structure_rows,
                    structural_fields=baseline_fields,
                    expected_row_count=expected_weekly_row_count,
                    quality_error=reparse_quality_error,
                    quality_detail=reparse_quality_detail,
                    first_pass_model=llm_primary_model,
                    target_model=llm_repair_pass_model,
                )
                if main_provider == "openai":
                    repair_template["openai_ocr_prompt"] = repair_system_prompt
                    repair_template["openai_ocr_user_prompt"] = repair_user_prompt
                    repair_template["openai_ocr_enabled"] = True
                else:
                    repair_template["gemini_ocr_prompt"] = repair_system_prompt
                    repair_template["gemini_ocr_user_prompt"] = repair_user_prompt
                    repair_template["gemini_ocr_enabled"] = True
                try:
                    repaired_extracted = _run_reparse_with_heartbeat(
                        ocr_job_id,
                        processing_stage="inference",
                        result_state="processing",
                        metrics_patch=_current_reparse_quality_metadata(),
                        func=lambda: extract_fax_data(
                            llm_input_pdf_bytes,
                            repair_template,
                            facility_id=facility_id,
                            preferred_template_id=preferred_template_id,
                        ),
                    )
                    repaired_rows = repaired_extracted.table_rows or []
                    repaired_tokens = repaired_extracted.tokens or []
                    repaired_date_strings = repaired_extracted.date_strings or date_strings
                    repaired_grid = repaired_extracted.grid or grid
                    repaired_rows_for_quality = [
                        list(row) for row in repaired_rows if isinstance(row, list)
                    ]
                    repaired_quality_error, repaired_quality_detail = _evaluate_quantity_only_rows_quality(
                        rows=repaired_rows_for_quality,
                        template=repair_template,
                        expected_row_count=expected_weekly_row_count,
                        reference_rows=pipeline_rows_for_rescue,
                    )
                    use_repaired = _is_reparse_quality_improved(
                        before_error=reparse_quality_error,
                        before_detail=reparse_quality_detail,
                        after_error=repaired_quality_error,
                        after_detail=repaired_quality_detail,
                    )
                    if use_repaired:
                        rows = [list(row) for row in repaired_rows if isinstance(row, list)]
                        rows_for_quantity_quality = repaired_rows_for_quality
                        tokens = repaired_tokens
                        date_strings = repaired_date_strings
                        grid = repaired_grid
                        extracted_data = repaired_extracted
                        reparse_quality_error = repaired_quality_error
                        reparse_quality_detail = repaired_quality_detail
                        llm_finish_reason = _extract_llm_finish_reason(repaired_extracted)
                        llm_truncated_output = _is_truncated_llm_output(repaired_extracted)
                        llm_repair_pass_applied = True
                        llm_repair_pass_reason = quality_error
                        template_to_use = repair_template
                        repaired_debug = (
                            repaired_extracted.provider_debug
                            if isinstance(repaired_extracted.provider_debug, dict)
                            else {}
                        )
                        repaired_model = str(repaired_debug.get("model") or "").strip()
                        if repaired_model:
                            llm_repair_pass_model = repaired_model
                        effective_prompt = _resolve_reparse_prompt_text(
                            provider=main_provider,
                            template=repair_template,
                            user_prompt=ocr_prompt,
                        )
                except OCRPipelineOutputPendingError:
                    raise
                except Exception as exc:  # noqa: BLE001
                    llm_repair_pass_error = str(exc)
                    logger.warning(
                        "Reparse repair pass failed provider={} error={}",
                        main_provider,
                        llm_repair_pass_error,
                    )
        if (
            main_provider in {"openai", "gemini"}
            and rows
            and not llm_rows_replaced_with_pipeline
        ):
            _, baseline_reference_rows, _, _ = _resolve_reparse_baseline_rows_for_structure(llm_reparse_baseline)
            audit_reference_rows = baseline_reference_rows or [
                list(row) for row in pipeline_rows_for_rescue if isinstance(row, list)
            ]
            audit_expected_row_count = _resolve_llm_expected_row_count(
                menu_expected_row_count=expected_weekly_row_count,
                pipeline_rows=pipeline_rows_for_rescue,
                observed_rows=[list(row) for row in rows if isinstance(row, list)],
                anchor_date_count=len(pipeline_anchor_dates),
            )
            llm_second_pass_audit = _run_optional_llm_reparse_audit(
                job_id=ocr_job_id,
                processing_stage="validation",
                pdf_bytes=llm_input_pdf_bytes,
                provider=main_provider,
                template=template_to_use,
                facility_id=facility_id,
                preferred_template_id=preferred_template_id,
                candidate_rows=[list(row) for row in rows if isinstance(row, list)],
                reference_rows=audit_reference_rows,
                baseline_rows=baseline_reference_rows,
                expected_row_count=audit_expected_row_count,
                metrics_patch=_current_reparse_quality_metadata(),
                result_state="processing",
            )
            llm_second_pass_audit = _augment_llm_reparse_audit_with_structural_feedback(
                llm_audit=llm_second_pass_audit,
                candidate_rows=[list(row) for row in rows if isinstance(row, list)],
                template=template_to_use,
                baseline_fields=_resolve_reparse_baseline_rows_for_structure(llm_reparse_baseline)[0],
                baseline_structure_rows=baseline_reference_rows,
                reference_rows=[list(row) for row in pipeline_rows_for_rescue if isinstance(row, list)],
                reference_fields=_row_fields_from_template(template_to_use) or _resolve_reparse_baseline_rows_for_structure(llm_reparse_baseline)[0],
            )
            if _llm_reparse_audit_requires_second_pass(llm_second_pass_audit):
                second_pass_template = dict(template_to_use)
                baseline_fields, baseline_structure_rows, _, _ = _resolve_reparse_baseline_rows_for_structure(
                    llm_reparse_baseline
                )
                use_structural_repair_prompt = (
                    llm_quantity_only_active
                    and _llm_reparse_audit_requires_structural_repair_prompt(llm_second_pass_audit)
                )
                if use_structural_repair_prompt:
                    second_pass_model = _resolve_provider_model_name(
                        provider=main_provider,
                        template=second_pass_template,
                    )
                    repair_system_prompt, repair_user_prompt = _build_quantity_only_repair_prompts(
                        provider=main_provider,
                        template=second_pass_template,
                        current_rows=[list(row) for row in rows if isinstance(row, list)],
                        baseline_rows=baseline_structure_rows,
                        baseline_fields=baseline_fields,
                        structural_rows=baseline_structure_rows,
                        structural_fields=baseline_fields,
                        expected_row_count=expected_weekly_row_count,
                        quality_error="sheet_structural_drift",
                        quality_detail={"evaluator_feedback": llm_second_pass_audit or {}},
                        first_pass_model=llm_primary_model,
                        target_model=second_pass_model,
                        evaluator_feedback=llm_second_pass_audit,
                    )
                    if main_provider == "openai":
                        second_pass_template["openai_ocr_prompt"] = repair_system_prompt
                        second_pass_template["openai_ocr_user_prompt"] = repair_user_prompt
                        second_pass_template["openai_ocr_enabled"] = True
                    else:
                        second_pass_template["gemini_ocr_prompt"] = repair_system_prompt
                        second_pass_template["gemini_ocr_user_prompt"] = repair_user_prompt
                        second_pass_template["gemini_ocr_enabled"] = True
                else:
                    second_pass_prompt = _build_llm_assist_prompt(
                        provider=main_provider,
                        template=second_pass_template,
                        pipeline_output=pipeline_output_payload,
                        llm_assist=True,
                        prompt_preset=prompt_preset,
                        failure_context=auto_fallback_context,
                        baseline=llm_reparse_baseline,
                        evaluator_feedback=llm_second_pass_audit,
                        draft_rows_override=[list(row) for row in rows if isinstance(row, list)],
                        draft_rows_label="First LLM inference candidate rows",
                        first_pass_rows_override=[list(row) for row in pipeline_rows_for_rescue if isinstance(row, list)],
                    )
                    if second_pass_prompt:
                        if main_provider == "openai":
                            second_pass_template["openai_ocr_prompt"] = second_pass_prompt
                            second_pass_template["openai_ocr_enabled"] = True
                            if ocr_prompt and ocr_prompt.strip():
                                second_pass_template["openai_ocr_user_prompt"] = ocr_prompt.strip()
                        else:
                            second_pass_template["gemini_ocr_prompt"] = second_pass_prompt
                            second_pass_template["gemini_ocr_enabled"] = True
                            if ocr_prompt and ocr_prompt.strip():
                                second_pass_template["gemini_ocr_user_prompt"] = ocr_prompt.strip()
                try:
                    second_extracted = _run_reparse_with_heartbeat(
                        ocr_job_id,
                        processing_stage="inference",
                        result_state="processing",
                        metrics_patch=_current_reparse_quality_metadata(),
                        func=lambda: extract_fax_data(
                            llm_input_pdf_bytes,
                            second_pass_template,
                            facility_id=facility_id,
                            preferred_template_id=preferred_template_id,
                        ),
                    )
                    second_rows = [list(row) for row in (second_extracted.table_rows or []) if isinstance(row, list)]
                    if second_rows:
                        rows = second_rows
                        tokens = second_extracted.tokens or []
                        date_strings = second_extracted.date_strings or date_strings
                        grid = second_extracted.grid or grid
                        extracted_data = second_extracted
                        llm_finish_reason = _extract_llm_finish_reason(second_extracted)
                        llm_truncated_output = _is_truncated_llm_output(second_extracted)
                        llm_feedback_second_pass_applied = True
                        second_debug = (
                            second_extracted.provider_debug
                            if isinstance(second_extracted.provider_debug, dict)
                            else {}
                        )
                        second_model = str(second_debug.get("model") or "").strip()
                        if second_model:
                            llm_repair_pass_model = second_model
                        template_to_use = second_pass_template
                        effective_prompt = _resolve_reparse_prompt_text(
                            provider=main_provider,
                            template=second_pass_template,
                            user_prompt=ocr_prompt,
                        )
                except OCRPipelineOutputPendingError:
                    raise
                except Exception as exc:  # noqa: BLE001
                    llm_feedback_second_pass_error = str(exc)
                    logger.warning(
                        "Reparse evaluator-guided second pass failed provider={} error={}",
                        main_provider,
                        llm_feedback_second_pass_error,
                    )
        if main_provider in {"openai", "gemini"}:
            final_debug = (
                extracted_data.provider_debug
                if extracted_data is not None and isinstance(extracted_data.provider_debug, dict)
                else {}
            )
            final_model = llm_repair_pass_model or llm_primary_model
            if not final_model and isinstance(final_debug, dict):
                final_model = str(final_debug.get("model") or "").strip() or None
            reparse_cost_info = _estimate_reparse_llm_cost(
                provider=main_provider,
                model=final_model,
                provider_debug=final_debug,
            )
            if reparse_cost_info:
                if isinstance(final_debug, dict):
                    final_debug = dict(final_debug)
                    final_debug["cost_estimate"] = reparse_cost_info
                    if extracted_data is not None:
                        extracted_data.provider_debug = final_debug
                if reparse_cost_info.get("over_soft_limit"):
                    logger.warning(
                        "Reparse LLM estimated cost over soft limit",
                        order_id=order_id,
                        provider=main_provider,
                        model=final_model,
                        estimated_cost_usd=reparse_cost_info.get("estimated_cost_usd"),
                        soft_limit_usd=reparse_cost_info.get("soft_limit_usd"),
                    )
        sample_row_text = ""
        if rows:
            try:
                sample_row_text = str(rows[0])[:320]
            except Exception:
                sample_row_text = ""
        logger.info(
            "Reparse extracted OCR rows provider={} rows={} dates={} tokens={} sample_row={}",
            main_provider,
            len(rows),
            len(date_strings),
            len(tokens),
            sample_row_text,
        )
        _maybe_dump_reparse_debug(order_id, message_id, extracted_data, tokens)
    except OCRPipelineOutputPendingError as exc:
        pending_result = _mark_reparse_job_awaiting_output(
            ocr_job_id, input_reference=exc.input_reference, output_reference=exc.output_reference,
            metrics_patch=_current_reparse_quality_metadata(), recovery_delay_seconds=exc.timeout_seconds,
        )
        return (pending_result, None) if pending_result is not None else (None, "ocr_pending_write_rejected")
    except Exception as exc:  # noqa: BLE001
        main_ocr_error = str(exc)
        logger.warning("Main OCR reparse failed (provider={}): {}", main_provider, str(exc))
        detailed_main_ocr_failure = f"main_ocr_failed:{main_provider}"
        if main_ocr_error.strip():
            detailed_main_ocr_failure = f"{detailed_main_ocr_failure}:{main_ocr_error.strip()}"
        llm_upstream_failure = bool(
            llm_assist
            or inference_provider in {"openai", "gemini"}
            or main_provider in {"openai", "gemini"}
        )
        if llm_upstream_failure:
            _update_reparse_job_progress(
                ocr_job_id,
                status="failed",
                processing_stage="inference",
                result_state="hard_failed",
                error_message=detailed_main_ocr_failure,
                metrics_patch={
                    **_current_reparse_quality_metadata(),
                    "error": detailed_main_ocr_failure,
                    "upstream_error_detail": main_ocr_error.strip() or None,
                    "confirmed_lines_retained": bool(before_count > 0),
                },
            )
            _maybe_dump_reparse_debug(
                order_id,
                message_id,
                None,
                [],
                None,
                error=detailed_main_ocr_failure,
            )
        else:
            _update_reparse_job_progress(
                ocr_job_id,
                status="failed",
                processing_stage="inference",
                result_state="hard_failed",
                error_message=detailed_main_ocr_failure,
                metrics_patch={
                    **_current_reparse_quality_metadata(),
                    "error": detailed_main_ocr_failure,
                    "upstream_error_detail": main_ocr_error.strip() or None,
                    "confirmed_lines_retained": bool(before_count > 0),
                },
            )
        try:
            rejected_result = _persist_reparse_diagnostics(
                order_id, pipeline_output_payload, ocr_job_id,
                {"error": detailed_main_ocr_failure, "provider": main_provider},
            )
        except Exception as persist_error:  # noqa: BLE001
            return None, f"{detailed_main_ocr_failure}:{persist_error}"
        return rejected_result, detailed_main_ocr_failure

    default_date = None
    if date_strings:
        parsed_dates = []
        for raw in date_strings:
            parsed = parse_date_string(raw, received_at, policy=policy, explicit_week=require_explicit_ingest_week(existing_week_code))
            if parsed:
                parsed_dates.append(parsed)
        if parsed_dates:
            default_date = min(parsed_dates)
    strict_llm_quantity = bool(
        llm_assist
        or inference_provider in {"openai", "gemini"}
        or main_provider in {"openai", "gemini"}
    )
    reparse_quantity_rules = _build_reparse_quantity_rules(
        policy.get("quantity_rules", {}),
        strict_llm_quantity=strict_llm_quantity,
    )
    if (
        main_provider in {"openai", "gemini"}
        and llm_quantity_only_active
        and rows
        and pipeline_rows_for_rescue
        and isinstance(llm_reparse_baseline, dict)
    ):
        baseline_fields, baseline_structure_rows, _, _ = _resolve_reparse_baseline_rows_for_structure(
            llm_reparse_baseline
        )
        final_realigned_rows, final_blank_anchor_realign = _realign_quantity_only_rows_to_structural_blank_anchors(
            rows=[list(row) for row in rows if isinstance(row, list)],
            template=template_to_use,
            structural_fields=baseline_fields,
            structural_rows=baseline_structure_rows,
            reference_rows=[list(row) for row in pipeline_rows_for_rescue if isinstance(row, list)],
            reference_fields=_row_fields_from_template(template_to_use) or baseline_fields,
        )
        if isinstance(final_blank_anchor_realign, dict) and final_blank_anchor_realign:
            rows = final_realigned_rows
            blank_anchor_realign = final_blank_anchor_realign
            if extracted_data is not None:
                extracted_data.table_rows = [list(row) for row in final_realigned_rows]
                provider_debug = (
                    extracted_data.provider_debug if isinstance(extracted_data.provider_debug, dict) else {}
                )
                provider_debug = dict(provider_debug)
                provider_debug["blank_anchor_realign"] = final_blank_anchor_realign
                extracted_data.provider_debug = provider_debug
        should_project_rows = _should_project_quantity_rows_to_structural_rows(
            rows=[list(row) for row in rows if isinstance(row, list)],
            structural_rows=baseline_structure_rows,
            template=template_to_use,
        )
        if should_project_rows:
            projected_rows, projected_stats = _project_quantity_only_rows_onto_structural_rows(
                rows=[list(row) for row in rows if isinstance(row, list)],
                template=template_to_use,
                structural_fields=baseline_fields,
                structural_rows=baseline_structure_rows,
            )
            if isinstance(projected_stats, dict) and projected_stats:
                rows = projected_rows
                structural_row_projection = projected_stats
                if extracted_data is not None:
                    extracted_data.table_rows = [list(row) for row in projected_rows]
                    provider_debug = (
                        extracted_data.provider_debug if isinstance(extracted_data.provider_debug, dict) else {}
                    )
                    provider_debug = dict(provider_debug)
                    provider_debug["structural_row_projection"] = projected_stats
                    extracted_data.provider_debug = provider_debug
    if main_provider in {"openai", "gemini"} and not preparse_validation_error:
        try:
            raw_recognizer = fax_extractor.require_raw_recognizer_payload(
                getattr(extracted_data, "recognizer_payload", None),
            )
        except ValueError as exc:
            preparse_validation_error = str(exc)
        else:
            # Validate the returned source, not aligned/merged presentation rows.
            quantity_rows = fax_extractor._rows_from_pipeline_payload(
                deepcopy(raw_recognizer), template_to_use,
            ) or []
            quantity_issues = _canonical_quantity_cell_issues(
                quantity_rows, _row_fields_from_template(template_to_use),
            )
            if not quantity_rows:
                preparse_validation_error = "lines_empty"
            elif quantity_issues:
                preparse_validation_error = "sheet_ocr_review_required"
                preparse_validation_detail = {"cell_issues": quantity_issues}
    if llm_full_table_active and not preparse_validation_error:
        candidate_returned_row_indexes = None
        candidate_returned_field_map = None
        authoritative_quantity_rows = None
        authoritative_quantity_projection = None
        if (
            extracted_data is not None
            and isinstance(extracted_data.provider_debug, dict)
            and isinstance(extracted_data.provider_debug.get("returned_row_indexes"), list)
        ):
            candidate_returned_row_indexes = [
                int(item)
                for item in extracted_data.provider_debug.get("returned_row_indexes")
                if str(item).strip().isdigit()
            ]
        if (
            extracted_data is not None
            and isinstance(extracted_data.provider_debug, dict)
            and isinstance(extracted_data.provider_debug.get("returned_row_fields"), dict)
        ):
            candidate_returned_field_map = {}
            for row_index, fields_for_row in extracted_data.provider_debug.get("returned_row_fields").items():
                try:
                    normalized_row_index = int(row_index)
                except Exception:
                    continue
                if not isinstance(fields_for_row, list):
                    continue
                normalized_fields = {
                    str(field or "").strip()
                    for field in fields_for_row
                    if str(field or "").strip()
                }
                if normalized_fields:
                    candidate_returned_field_map[normalized_row_index] = normalized_fields
        latest_draft_for_reparse = captured_read_input.get("draft")
        preserve_current_quantity_baseline = apply_gate_service.has_clean_saved_draft(latest_draft_for_reparse)
        quantity_projection_error = None
        if not preserve_current_quantity_baseline:
            try:
                authoritative_quantity_rows, authoritative_quantity_projection = _build_reparse_authoritative_quantity_baseline_rows(
                    baseline=llm_reparse_baseline,
                    template=template_to_use if isinstance(template_to_use, dict) else None,
                )
            except _CanonicalOcrProjectionError as exc:
                quantity_projection_error = str(exc)
        if quantity_projection_error:
            merged_rows = []
            llm_full_table_result = {"error": quantity_projection_error, "detail": {}}
        else:
            merged_rows, llm_full_table_result = _validate_and_merge_reparse_full_table_candidate(
                baseline=llm_reparse_baseline,
                candidate_rows=rows,
                candidate_returned_row_indexes=candidate_returned_row_indexes,
                candidate_returned_field_map=candidate_returned_field_map,
                authoritative_quantity_rows=authoritative_quantity_rows,
            )
        llm_full_table_merge_stats = dict(llm_full_table_result.get("detail") or {})
        if isinstance(authoritative_quantity_projection, dict) and authoritative_quantity_projection:
            llm_full_table_merge_stats["authoritative_quantity_projection"] = authoritative_quantity_projection
        provider_debug = (
            extracted_data.provider_debug if extracted_data is not None and isinstance(extracted_data.provider_debug, dict) else {}
        )
        provider_debug = dict(provider_debug)
        provider_debug["llm_full_table_mode"] = True
        provider_debug["llm_full_table_merge"] = llm_full_table_merge_stats
        if extracted_data is not None:
            extracted_data.provider_debug = provider_debug
        if llm_full_table_result.get("error"):
            preparse_validation_error = str(llm_full_table_result.get("error") or "").strip() or None
            preparse_validation_detail = llm_full_table_merge_stats or {}
        else:
            rows = [list(row) for row in merged_rows]
            if extracted_data is not None:
                extracted_data.table_rows = [list(row) for row in rows]
    lines = parse_order_lines(
        rows,
        template_to_use,
        received_at,
        reparse_quantity_rules,
        default_date=default_date,
        tokens=tokens,
        grid=grid.__dict__ if grid else None,
        pdf_bytes=llm_input_pdf_bytes if main_provider in {"openai", "gemini"} else pdf_bytes,
        date_policy=policy,
        explicit_week=require_explicit_ingest_week(existing_week_code),
    ) if not preparse_validation_error else []
    if not isinstance(pipeline_output_payload, dict) and pipeline_output_ref:
        pipeline_output_payload = _load_pipeline_output_with_retry(pipeline_output_ref)
    parsed_output_for_debug = deepcopy(pipeline_output_payload) if isinstance(pipeline_output_payload, dict) else None
    if isinstance(parsed_output_for_debug, dict):
        parsed_output_for_debug["_reparse_recognizer_result"] = {
            "pdf_receipt": deepcopy(getattr(
                llm_input_pdf_bytes if main_provider in {"openai", "gemini"} else pdf_bytes,
                "selected_pdf_receipt", None,
            )),
            "fields": _row_fields_from_template(template_to_use),
            "header": _sheet_header_from_template(_row_fields_from_template(template_to_use), template_to_use),
            "rows": deepcopy(rows), "date_strings": deepcopy(date_strings),
            "provider": main_provider,
            "provider_debug": deepcopy(getattr(extracted_data, "provider_debug", None)),
            "raw_recognizer_payload": deepcopy(getattr(extracted_data, "recognizer_payload", None)),
        }
    provider_fallback_blocked = False
    if (
        not lines
        and not preparse_validation_error
        and not llm_assist
        and main_provider not in {"openai", "gemini"}
        and not auto_fallback_applied
    ):
        provider_fallback_blocked = True
    if not lines and preparse_validation_error in {None, "lines_empty"}:
        sample_row = rows[0] if rows else None
        effective_provider = main_provider or "unknown"
        requested_provider_label = requested_provider or ""
        lines_empty_error = "provider_fallback_blocked" if provider_fallback_blocked else "lines_empty"
        if requested_provider_label and effective_provider != requested_provider_label:
            lines_empty_error = (
                f"lines_empty:provider_fallback:{requested_provider_label}->{effective_provider}"
            )
        sample_row_text = ""
        if sample_row is not None:
            try:
                sample_row_text = str(sample_row)[:320]
            except Exception:
                sample_row_text = ""
        logger.warning(
            "No lines extracted provider={} requested={} row_count={} sample_row={}",
            main_provider,
            requested_provider,
            len(rows),
            sample_row_text,
        )
        debug_payload = _build_reparse_debug_payload(
            provider=effective_provider,
            requested_provider=requested_provider_label or None,
            llm_assist=bool(llm_assist),
            rows=rows,
            lines_count=0,
            before_count=before_count,
            after_count=0,
            changed=False,
            date_strings=date_strings,
            extracted=extracted_data,
            parsed_output=parsed_output_for_debug,
            error=main_ocr_error,
            request_prompt=effective_prompt,
            normalized_lines=lines,
            reject_reasons=[lines_empty_error],
            llm_quantity_only_merge=llm_quantity_only_merge_stats or None,
            structural_row_projection=structural_row_projection,
            llm_cost=reparse_cost_info,
            llm_audit=llm_audit_result,
            pdf_variant_used=str(llm_input_pdf_meta.get("used") or "raw"),
            pdf_variant_fallback_reason=(
                str(llm_input_pdf_meta.get("fallback_reason") or "").strip() or None
            ),
            quality_metadata=_current_reparse_quality_metadata(),
        )
        if auto_fallback_applied:
            debug_payload["auto_fallback"] = dict(auto_fallback_context or {})
        if isinstance(llm_pre_inference_audit, dict) and llm_pre_inference_audit:
            debug_payload["llm_pre_inference_audit"] = llm_pre_inference_audit
        if isinstance(llm_second_pass_audit, dict) and llm_second_pass_audit:
            debug_payload["llm_second_pass_audit"] = llm_second_pass_audit
        if llm_feedback_second_pass_applied:
            debug_payload["llm_feedback_second_pass_applied"] = True
        if llm_feedback_second_pass_error:
            debug_payload["llm_feedback_second_pass_error"] = llm_feedback_second_pass_error
        if isinstance(blank_anchor_realign, dict) and blank_anchor_realign:
            debug_payload["blank_anchor_realign"] = blank_anchor_realign
        try:
            context_conflict = _order_context_conflict_detail(
                order_id=order_id,
                expected_facility_code=facility_id,
                expected_week_code=existing_week_code,
                expected_document_uri=document_uri,
                expected_lines_updated_at=existing_lines_updated_at,
            )
            if context_conflict is not None:
                _update_reparse_job_progress(
                    ocr_job_id,
                    status="failed",
                    processing_stage="stale_context",
                    result_state="hard_failed",
                    error_message="stale_order_context",
                    metrics_patch={
                        "error": "stale_order_context",
                        "context_conflict": context_conflict,
                        "confirmed_lines_retained": bool(before_count > 0),
                        **_current_reparse_quality_metadata(),
                    },
                )
                return None, "stale_order_context"
        except Exception as exc:  # noqa: BLE001
            logger.warning("Failed to save OCR debug cache on lines_empty", error=str(exc))
        _update_reparse_job_progress(
            ocr_job_id,
            status="failed",
            processing_stage="line_parse",
            result_state="hard_failed",
            error_message=lines_empty_error,
            metrics_patch={
                "provider": effective_provider,
                "requested_provider": requested_provider_label or None,
                "row_count": len(rows),
                "line_count": 0,
                "llm_assist": bool(llm_assist),
                "finish_reason": llm_finish_reason,
                "truncated_output": bool(llm_truncated_output),
                "rows_replaced_with_pipeline": bool(llm_rows_replaced_with_pipeline),
                "llm_quantity_only_merge": llm_quantity_only_merge_stats or None,
                "structural_row_projection": structural_row_projection or None,
                "primary_model": llm_primary_model,
                "repair_pass_applied": bool(llm_repair_pass_applied),
                "repair_pass_reason": llm_repair_pass_reason,
                "repair_pass_error": llm_repair_pass_error,
                "repair_pass_model": llm_repair_pass_model,
                "quality_error": reparse_quality_error,
                "quality_detail": reparse_quality_detail or {},
                "before_count": before_count,
                "after_count": 0,
                "changed": False,
                "error": lines_empty_error,
                "reject_reasons": [lines_empty_error],
                "llm_cost": reparse_cost_info or None,
                "llm_audit": llm_audit_result or None,
                "llm_pre_inference_audit": llm_pre_inference_audit or None,
                "llm_second_pass_audit": llm_second_pass_audit or None,
                "reused_first_pass": bool(reused_first_pass_payload),
                "pipeline_run_skipped": bool(reused_first_pass_payload),
                "llm_feedback_second_pass_applied": bool(llm_feedback_second_pass_applied),
                "llm_feedback_second_pass_error": llm_feedback_second_pass_error,
                "blank_anchor_realign": blank_anchor_realign or None,
                "auto_fallback_applied": bool(auto_fallback_applied),
                "auto_fallback_from_provider": auto_fallback_from_provider,
                "auto_fallback_reason": auto_fallback_reason,
                "pdf_variant_used": str(llm_input_pdf_meta.get("used") or "raw"),
                "pdf_variant_fallback_reason": (
                    str(llm_input_pdf_meta.get("fallback_reason") or "").strip() or None
                ),
                "confirmed_lines_retained": bool(before_count > 0),
                **_current_reparse_quality_metadata(),
            },
        )
        try:
            rejected_result = _persist_reparse_diagnostics(
                order_id, parsed_output_for_debug, ocr_job_id, debug_payload,
            )
        except Exception as exc:  # noqa: BLE001
            return None, str(exc)
        return rejected_result, lines_empty_error
    min_ratio = float(policy.get("menu_match_min_ratio", 0.72))
    week_resolution_lines: list[dict[str, Any]] = []
    for line in lines:
        if not isinstance(line, dict):
            continue
        normalized = dict(line)
        normalized["date"] = _parse_date_value(normalized.get("date"))
        week_resolution_lines.append(normalized)
    line_dates = [
        line.get("date")
        for line in week_resolution_lines
        if isinstance(line.get("date"), date)
    ]
    derived_week_id = month_id_from_dates(line_dates, received_at, policy, explicit_week=existing_week_code) if line_dates else None
    week_payload = parsed_output_for_debug if isinstance(parsed_output_for_debug, dict) else None
    week_id = _resolve_reparse_own_week(
        captured_week=existing_week_code,
        received_at=received_at,
        lines=week_resolution_lines,
        own_payload=week_payload,
    )
    if not week_id:
        return _rejected_reparse_result(order_id, week_payload, ocr_job_id, "week_unresolved")
    pipeline_payload_dates: set[date] = set()
    if isinstance(week_payload, dict):
        pipeline_payload_dates = {
            item
            for item in _collect_sheet_dates_from_payload(week_payload, received_at, template_to_use, explicit_week=require_explicit_ingest_week(existing_week_code))
            if isinstance(item, date)
        }
    reparse_position_entries = _build_reparse_position_menu_entries(
        week_id=week_id,
        template=template_to_use,
        facility_id=facility_id,
        lines=week_resolution_lines,
        rows=[list(row) for row in rows if isinstance(row, list)],
        parsed_output=week_payload,
        existing_lines=existing_line_anchors,
        extra_payload_dates=pipeline_payload_dates,
        received_at=received_at,
    )
    if "rows_for_quantity_quality" not in locals():
        rows_for_quantity_quality = [list(row) for row in rows if isinstance(row, list)]
    quantity_only_validation_enabled = bool(
        main_provider in {"openai", "gemini"}
        and llm_quantity_only_active
        and not llm_rows_replaced_with_pipeline
        and _rows_look_like_quantity_only(
            rows=[list(row) for row in rows_for_quantity_quality if isinstance(row, list)],
            template=template_to_use,
            rows_are_body_only=bool(reparse_quantity_rules.get("rows_are_body_only")),
        )
    )
    if (
        main_provider in {"openai", "gemini"}
        and llm_quantity_only_active
        and not llm_rows_replaced_with_pipeline
    ):
        week_menu_row_count = len(_build_position_menu_entries_safe(week_id, facility_id)) if week_id else 0
        quality_anchor_dates = {
            item
            for item in _collect_line_dates_for_position_scope(week_resolution_lines)
            if isinstance(item, date)
        } | pipeline_payload_dates
        quality_expected_row_count = _resolve_llm_expected_row_count(
            menu_expected_row_count=len(reparse_position_entries),
            fallback_expected_row_count=expected_weekly_row_count or week_menu_row_count,
            pipeline_rows=pipeline_rows_for_rescue,
            observed_rows=rows_for_quantity_quality,
            anchor_date_count=len(quality_anchor_dates),
        )
        if quality_expected_row_count > 0:
            if quantity_only_validation_enabled:
                reparse_quality_error, reparse_quality_detail = _evaluate_quantity_only_rows_quality(
                    rows=rows_for_quantity_quality,
                    template=template_to_use,
                    expected_row_count=quality_expected_row_count,
                    reference_rows=pipeline_rows_for_rescue,
                )
            llm_audit_result = _run_optional_llm_reparse_audit(
                job_id=ocr_job_id,
                processing_stage="validation",
                pdf_bytes=llm_input_pdf_bytes,
                provider=main_provider,
                template=template_to_use,
                facility_id=facility_id,
                preferred_template_id=preferred_template_id,
                candidate_rows=[list(row) for row in rows if isinstance(row, list)],
                reference_rows=[list(row) for row in pipeline_rows_for_rescue if isinstance(row, list)],
                baseline_rows=_resolve_reparse_baseline_rows_for_structure(llm_reparse_baseline)[1],
                expected_row_count=quality_expected_row_count,
                metrics_patch=_current_reparse_quality_metadata(),
                result_state="processing",
            )
            llm_audit_result = _augment_llm_reparse_audit_with_structural_feedback(
                llm_audit=llm_audit_result,
                candidate_rows=[list(row) for row in rows if isinstance(row, list)],
                template=template_to_use,
                baseline_fields=_resolve_reparse_baseline_rows_for_structure(llm_reparse_baseline)[0],
                baseline_structure_rows=_resolve_reparse_baseline_rows_for_structure(llm_reparse_baseline)[1],
                reference_rows=[list(row) for row in pipeline_rows_for_rescue if isinstance(row, list)],
                reference_fields=_row_fields_from_template(template_to_use) or _resolve_reparse_baseline_rows_for_structure(llm_reparse_baseline)[0],
            )
    if week_id:
        lines = _apply_menu_matching(lines, week_id, facility_id, min_ratio)
    lines, quantity_sanitize_stats = _sanitize_reparse_line_quantities(lines)
    if quantity_sanitize_stats and (
        quantity_sanitize_stats.get("quantity_adjusted", 0) > 0
        or quantity_sanitize_stats.get("quantity_dropped", 0) > 0
        or quantity_sanitize_stats.get("lines_dropped", 0) > 0
    ):
        logger.info(
            "Reparse quantity sanitize applied order_id={} adjusted={} dropped={} lines_dropped={} max_abs={}",
            order_id,
            quantity_sanitize_stats.get("quantity_adjusted", 0),
            quantity_sanitize_stats.get("quantity_dropped", 0),
            quantity_sanitize_stats.get("lines_dropped", 0),
            quantity_sanitize_stats.get("max_abs_qty"),
        )
    _update_reparse_job_progress(
        ocr_job_id,
        status="running",
        processing_stage="validation",
        result_state="processing",
        metrics_patch=_current_reparse_quality_metadata(),
    )
    validation_error = preparse_validation_error
    validation_detail = dict(preparse_validation_detail or {}) if isinstance(preparse_validation_detail, dict) else None
    if not validation_error:
        validation_error, validation_detail = _validate_reparse_lines_against_weekly_menu(
            lines=lines,
            week_id=week_id,
            facility_id=facility_id,
            ocr_rows=rows,
            template=template_to_use,
            entries_override=reparse_position_entries if reparse_position_entries else None,
            rows_are_body_only=bool(reparse_quantity_rules.get("rows_are_body_only")),
        )
    date_anchor_error: str | None = None
    date_anchor_detail: dict[str, Any] | None = None
    blank_anchor_error: str | None = None
    blank_anchor_detail: dict[str, Any] | None = None
    blank_anchor_validation_enabled = bool(quantity_only_validation_enabled and pipeline_rows_for_rescue)
    if blank_anchor_validation_enabled:
        baseline_fields, baseline_structure_rows, _, _ = _resolve_reparse_baseline_rows_for_structure(
            llm_reparse_baseline
        )
        blank_anchor_error, blank_anchor_detail = _validate_reparse_blank_anchor_drift(
            lines=lines,
            structural_fields=baseline_fields,
            structural_rows=baseline_structure_rows,
            reference_rows=[list(row) for row in pipeline_rows_for_rescue if isinstance(row, list)],
            reference_fields=_row_fields_from_template(template_to_use) or baseline_fields,
        )
    if (
        main_provider in {"openai", "gemini"}
        and llm_quantity_only_active
        and existing_line_anchors
    ):
        date_anchor_error, date_anchor_detail = _validate_reparse_date_anchor_stability(
            previous_lines=existing_line_anchors,
            candidate_lines=lines,
        )
    if not validation_error and date_anchor_error:
        validation_error = date_anchor_error
        validation_detail = date_anchor_detail or {}
    if not validation_error and blank_anchor_error:
        validation_error = blank_anchor_error
        validation_detail = blank_anchor_detail or {}
    if not validation_error and reparse_quality_error:
        validation_error = reparse_quality_error
        validation_detail = reparse_quality_detail or {}
    structural_projection_error, structural_projection_detail = (
        _validate_structural_projection_requires_manual_review(
            llm_quantity_only_active=llm_quantity_only_active,
            structural_row_projection=structural_row_projection,
        )
    )
    if not validation_error and structural_projection_error:
        validation_error = structural_projection_error
        validation_detail = structural_projection_detail or {}
    line_count_error, line_count_detail = _evaluate_reparse_line_count_regression(
        provider=main_provider,
        llm_quantity_only_active=llm_quantity_only_active,
        before_count=before_count,
        after_count=len(lines),
    )
    if not validation_error and line_count_error:
        validation_error = line_count_error
        validation_detail = line_count_detail or {}
    if (
        isinstance(llm_audit_result, dict)
        and str(llm_audit_result.get("status") or "").lower() == "fail"
    ):
        if main_provider in {"openai", "gemini"} and feedback_retry_depth < 1:
            logger.info(
                "Retrying reparse with evaluator feedback order_id={} provider={} depth={}",
                order_id,
                main_provider,
                feedback_retry_depth + 1,
            )
            return reparse_order(
                order_id,
                ocr_prompt=ocr_prompt,
                ocr_provider=main_provider,
                llm_assist=True,
                auto_fallback_context=auto_fallback_context,
                evaluator_feedback=llm_audit_result,
                feedback_retry_depth=feedback_retry_depth + 1,
                draft_rows_override=[list(row) for row in rows if isinstance(row, list)],
                draft_rows_label="Previous failed LLM inference candidate rows",
                workflow_attempt_id=workflow_attempt_id,
                expected_workflow_revision=_workflow_ocr_revision.get(),
                ocr_job_id=ocr_job_id,
                _original_request=original_request,
            )
        if not validation_error:
            validation_error = "sheet_llm_audit_failed"
            validation_detail = {
                "quality_issue": "llm_audit",
                "llm_audit": llm_audit_result,
            }
    if (
        not validation_error
        and isinstance(reparse_cost_info, dict)
        and _read_reparse_bool_env("OCR_REPARSE_COST_ENFORCE_HARD_LIMIT", True)
        and bool(reparse_cost_info.get("over_hard_limit"))
    ):
        validation_error = "llm_cost_limit_exceeded"
        validation_detail = {
            "estimated_cost_usd": reparse_cost_info.get("estimated_cost_usd"),
            "hard_limit_usd": reparse_cost_info.get("hard_limit_usd"),
            "soft_limit_usd": reparse_cost_info.get("soft_limit_usd"),
            "provider": reparse_cost_info.get("provider"),
            "model": reparse_cost_info.get("model"),
            "usage": reparse_cost_info.get("usage"),
            "pricing": reparse_cost_info.get("pricing"),
        }
    validation_warning_reasons: list[str] = []
    validation_warning_detail: dict[str, Any] | None = None
    if validation_error and not preparse_validation_error and _is_soft_warning_validation_error(validation_error):
        normalized_warning = str(validation_error).strip()
        if normalized_warning:
            validation_warning_reasons = [normalized_warning]
        validation_warning_detail = validation_detail if isinstance(validation_detail, dict) else {}
        logger.warning(
            "Reparse validation warned but accepted",
            order_id=order_id,
            provider=main_provider,
            warning_reasons=validation_warning_reasons,
            detail=validation_warning_detail,
        )
        validation_error = None
        validation_detail = None

    if validation_error:
        logger.warning(
            "Reparse validation rejected",
            order_id=order_id,
            provider=main_provider,
            validation_error=validation_error,
            detail=validation_detail,
        )
        debug_payload = _build_reparse_debug_payload(
            provider=main_provider,
            requested_provider=requested_provider or None,
            llm_assist=bool(llm_assist),
            rows=rows,
            lines_count=len(lines),
            before_count=before_count,
            after_count=len(lines),
            changed=None,
            date_strings=date_strings,
            extracted=extracted_data,
            parsed_output=parsed_output_for_debug,
            error=validation_error,
            request_prompt=effective_prompt,
            normalized_lines=lines,
            reject_reasons=[validation_error],
            validation_detail=validation_detail,
            llm_quantity_only_merge=llm_quantity_only_merge_stats or None,
            llm_cost=reparse_cost_info,
            llm_audit=llm_audit_result,
            pdf_variant_used=str(llm_input_pdf_meta.get("used") or "raw"),
            pdf_variant_fallback_reason=(
                str(llm_input_pdf_meta.get("fallback_reason") or "").strip() or None
            ),
            quality_metadata=_current_reparse_quality_metadata(),
        )
        if auto_fallback_applied:
            debug_payload["auto_fallback"] = dict(auto_fallback_context or {})
        if isinstance(llm_pre_inference_audit, dict) and llm_pre_inference_audit:
            debug_payload["llm_pre_inference_audit"] = llm_pre_inference_audit
        if isinstance(llm_second_pass_audit, dict) and llm_second_pass_audit:
            debug_payload["llm_second_pass_audit"] = llm_second_pass_audit
        if llm_feedback_second_pass_applied:
            debug_payload["llm_feedback_second_pass_applied"] = True
        if llm_feedback_second_pass_error:
            debug_payload["llm_feedback_second_pass_error"] = llm_feedback_second_pass_error
        if isinstance(blank_anchor_realign, dict) and blank_anchor_realign:
            debug_payload["blank_anchor_realign"] = blank_anchor_realign
        rejected_result = None
        try:
            if rows and isinstance(rows, list) and isinstance(parsed_output_for_debug, dict):
                rejected_result = _save_reparse_candidate_as_draft(
                    order_id=order_id,
                    template=template_to_use,
                    rows=[list(row) for row in rows if isinstance(row, list)],
                    before_digest=before_digest,
                    raw_output_override=parsed_output_for_debug,
                    workflow_job_id=ocr_job_id,
                    review_state="auto_apply_blocked",
                    review_blockers=[validation_error],
                    review_warnings=validation_warning_reasons,
                    diagnostics=debug_payload,
                )
            else:
                rejected_result = _persist_reparse_diagnostics(
                    order_id, parsed_output_for_debug, ocr_job_id, debug_payload,
                )
        except Exception as exc:  # noqa: BLE001
            logger.warning("Reparse rejected result persist failed", order_id=order_id, error=str(exc))
            return _rejected_reparse_result(
                order_id, parsed_output_for_debug, ocr_job_id, str(exc), debug_payload,
            )
        _update_reparse_job_progress(
            ocr_job_id,
            status="failed",
            processing_stage="rejected_review_saved" if rows else "validation",
            result_state="draft_ready_blocked" if rows else "hard_failed",
            error_message=validation_error,
            metrics_patch={
                "provider": main_provider,
                "requested_provider": requested_provider or None,
                "row_count": len(rows),
                "line_count": len(lines),
                "llm_assist": bool(llm_assist),
                "finish_reason": llm_finish_reason,
                "truncated_output": bool(llm_truncated_output),
                "rows_replaced_with_pipeline": bool(llm_rows_replaced_with_pipeline),
                "llm_quantity_only_merge": llm_quantity_only_merge_stats or None,
                "structural_row_projection": structural_row_projection or None,
                "before_count": before_count,
                "after_count": len(lines),
                "changed": False,
                "error": validation_error,
                "reject_reasons": [validation_error],
                "validation_detail": validation_detail or {},
                "primary_model": llm_primary_model,
                "repair_pass_applied": bool(llm_repair_pass_applied),
                "repair_pass_reason": llm_repair_pass_reason,
                "repair_pass_error": llm_repair_pass_error,
                "repair_pass_model": llm_repair_pass_model,
                "quality_error": reparse_quality_error,
                "quality_detail": reparse_quality_detail or {},
                "llm_cost": reparse_cost_info or None,
                "llm_audit": llm_audit_result or None,
                "llm_pre_inference_audit": llm_pre_inference_audit or None,
                "llm_second_pass_audit": llm_second_pass_audit or None,
                "llm_feedback_second_pass_applied": bool(llm_feedback_second_pass_applied),
                "llm_feedback_second_pass_error": llm_feedback_second_pass_error,
                "blank_anchor_realign": blank_anchor_realign or None,
                "auto_fallback_applied": bool(auto_fallback_applied),
                "auto_fallback_from_provider": auto_fallback_from_provider,
                "auto_fallback_reason": auto_fallback_reason,
                "pdf_variant_used": str(llm_input_pdf_meta.get("used") or "raw"),
                "pdf_variant_fallback_reason": (
                    str(llm_input_pdf_meta.get("fallback_reason") or "").strip() or None
                ),
                "confirmed_lines_retained": bool(before_count > 0),
                **_current_reparse_quality_metadata(),
            },
        )
        return rejected_result, validation_error
    lines = _ensure_unique_line_ids(lines)
    after_digest = _line_digest(lines)
    after_count = len(lines)
    reparse_changed = before_digest != after_digest

    _update_reparse_job_progress(
        ocr_job_id,
        status="running",
        processing_stage="apply",
        result_state="processing",
        metrics_patch=_current_reparse_quality_metadata(),
    )
    reparse_debug = _build_reparse_debug_payload(
        provider=main_provider,
        requested_provider=requested_provider or None,
        llm_assist=bool(llm_assist),
        rows=rows,
        lines_count=after_count,
        before_count=before_count,
        after_count=after_count,
        changed=reparse_changed,
        date_strings=date_strings,
        extracted=extracted_data,
        parsed_output=parsed_output_for_debug,
        error=main_ocr_error,
        request_prompt=effective_prompt,
        normalized_lines=lines,
        validation_detail=reparse_quality_detail,
        warning_reasons=validation_warning_reasons or None,
        warning_detail=validation_warning_detail or None,
        llm_quantity_only_merge=llm_quantity_only_merge_stats or None,
        structural_row_projection=structural_row_projection,
        llm_cost=reparse_cost_info,
        llm_audit=llm_audit_result,
        pdf_variant_used=str(llm_input_pdf_meta.get("used") or "raw"),
        pdf_variant_fallback_reason=(
            str(llm_input_pdf_meta.get("fallback_reason") or "").strip() or None
        ),
        quality_metadata=_current_reparse_quality_metadata(),
    )
    if auto_fallback_applied:
        reparse_debug["auto_fallback"] = dict(auto_fallback_context or {})
    if isinstance(llm_pre_inference_audit, dict) and llm_pre_inference_audit:
        reparse_debug["llm_pre_inference_audit"] = llm_pre_inference_audit
    if isinstance(llm_second_pass_audit, dict) and llm_second_pass_audit:
        reparse_debug["llm_second_pass_audit"] = llm_second_pass_audit
    if llm_feedback_second_pass_applied:
        reparse_debug["llm_feedback_second_pass_applied"] = True
    if llm_feedback_second_pass_error:
        reparse_debug["llm_feedback_second_pass_error"] = llm_feedback_second_pass_error
    if isinstance(blank_anchor_realign, dict) and blank_anchor_realign:
        reparse_debug["blank_anchor_realign"] = blank_anchor_realign
    terminal_metrics = {
            "provider": main_provider,
            "requested_provider": requested_provider or None,
            "row_count": len(rows),
            "line_count": after_count,
            "llm_assist": bool(llm_assist),
            "finish_reason": llm_finish_reason,
            "truncated_output": bool(llm_truncated_output),
            "rows_replaced_with_pipeline": bool(llm_rows_replaced_with_pipeline),
            "llm_quantity_only_merge": llm_quantity_only_merge_stats or None,
            "primary_model": llm_primary_model,
            "repair_pass_applied": bool(llm_repair_pass_applied),
            "repair_pass_reason": llm_repair_pass_reason,
            "repair_pass_error": llm_repair_pass_error,
            "repair_pass_model": llm_repair_pass_model,
            "quality_error": reparse_quality_error,
            "quality_detail": reparse_quality_detail or {},
            "warning_reasons": validation_warning_reasons or [],
            "warning_detail": validation_warning_detail or {},
            "llm_cost": reparse_cost_info or None,
            "llm_audit": llm_audit_result or None,
            "llm_pre_inference_audit": llm_pre_inference_audit or None,
            "llm_second_pass_audit": llm_second_pass_audit or None,
            "reused_first_pass": bool(reused_first_pass_payload),
            "pipeline_run_skipped": bool(reused_first_pass_payload),
            "llm_feedback_second_pass_applied": bool(llm_feedback_second_pass_applied),
            "llm_feedback_second_pass_error": llm_feedback_second_pass_error,
            "blank_anchor_realign": blank_anchor_realign or None,
            "structural_row_projection": structural_row_projection or None,
            "before_count": before_count,
            "after_count": after_count,
            "before_digest": before_digest,
            "after_digest": after_digest,
            "changed": reparse_changed,
            "auto_fallback_applied": bool(auto_fallback_applied),
            "auto_fallback_from_provider": auto_fallback_from_provider,
            "auto_fallback_reason": auto_fallback_reason,
            "pdf_variant_used": str(llm_input_pdf_meta.get("used") or "raw"),
            "pdf_variant_fallback_reason": (
                str(llm_input_pdf_meta.get("fallback_reason") or "").strip() or None
            ),
            "confirmed_lines_retained": False,
            **_current_reparse_quality_metadata(),
        }
    own_pipeline_payload = parsed_output_for_debug
    if own_pipeline_payload is None and pipeline_output_ref:
        own_pipeline_payload = _load_pipeline_output_with_retry(pipeline_output_ref)
    if not isinstance(own_pipeline_payload, dict):
        return None, "reparse_pipeline_result_missing"
    with _ocr_result_transaction() as session:
        if not _workflow_attempt_write_fence(session, ocr_job_id, order_id):
            return None, "workflow_attempt_superseded"
        order = session.get(Order, order_id)
        if order is None:
            return None, "order_not_found"
        context_conflict = _order_context_conflict_detail(
            order_id=order_id, expected_facility_code=facility_id,
            expected_week_code=existing_week_code, expected_document_uri=document_uri,
            expected_lines_updated_at=existing_lines_updated_at,
        )
        if context_conflict is not None:
            return None, "stale_order_context"
        persisted_evidence = persist_ocr_evidence_run(
            order_id, own_pipeline_payload, schema_version="v2_reparse_pipeline_result",
            producer_version="reparse_pipeline_result", source="reparse-pipeline-result",
            workflow_job_id=ocr_job_id, refresh_workflow=False,
            result_disposition="accepted", write_session=session,
        )
        if not isinstance(persisted_evidence, dict) or not persisted_evidence.get("id"):
            raise ValueError("reparse_evidence_persist_failed")
        reparse_evidence_run_id = persisted_evidence["id"]
        _replace_reparsed_lines(session, order, lines)
        _apply_reparsed_week(session, order, facility_id, week_id, derived_week_id)
        session.flush()
        session.refresh(order)
        execution_input = current_nonworkflow_execution()
        if execution_input is not None:
            advance_nonworkflow_order_input(session, execution_input, order)
        serialized = serialize_order(order, allow_unresolved_menu_amount=True)
        written_week = order.week_code
        cache_payload = deepcopy(own_pipeline_payload)
        cache_payload["_ocr_execution"] = deepcopy(persisted_evidence["payload_json"]["_ocr_execution"])
        cache_payload["_reparse_debug"] = reparse_debug
        cache_saved = _save_order_ocr_cache(
            order_id, cache_payload, job_id=ocr_job_id, persist_evidence=False,
            refresh_workflow=False, write_session=session,
        )
        if cache_saved is None:
            raise ValueError("reparse_cache_persist_failed")
        published = _publish_applied_reparse_revision(
            order_id=order_id, template=template_to_use,
            previous_sheet_context=previous_current_sheet_context,
            current_sheet_context={"row_ids": list((previous_current_sheet_context or {}).get("row_ids") or [])},
            ocr_rows=[list(row) for row in rows if isinstance(row, list)],
            raw_output_payload=cache_payload, provider=main_provider,
            llm_assist=bool(llm_assist), ocr_job_id=ocr_job_id,
            evidence_run_id=reparse_evidence_run_id, warning_reasons=validation_warning_reasons,
            write_session=session,
        )
        if published is None:
            raise ValueError("reparse_revision_persist_failed")
        serialized["terminal_receipt"] = _complete_ocr_rerun_in_session(
            session, order_id, ocr_job_id, persisted_evidence,
            error=None, metrics_patch=terminal_metrics,
        )
    try:
        record_event(
            "order_reparse", actor="system", target=order_id,
            fac=facility_id, wek=written_week, metadata={"line_count": len(lines)},
        )
    except Exception as exc:
        logger.warning("Reparse event failed after terminal commit", order_id=order_id, error=str(exc))
    serialized["reparse"] = {
        "before_count": before_count, "after_count": after_count,
        "before_digest": before_digest, "after_digest": after_digest,
        "provider": main_provider, "changed": reparse_changed,
        "warning_reasons": validation_warning_reasons or [],
        "warning_detail": validation_warning_detail or {},
        "llm_cost": reparse_cost_info or None, "adopted": False,
    }
    serialized["ocr_job_id"] = ocr_job_id
    serialized["reparse_evidence_run_id"] = reparse_evidence_run_id
    serialized["workflow_attempt_id"] = _workflow_ocr_attempt_id.get()
    serialized["workflow_revision"] = _workflow_ocr_revision.get()
    return serialized, serialized["terminal_receipt"]["error"]


def _maybe_dump_reparse_debug(
    order_id: str,
    message_id: Optional[str],
    extracted,
    tokens: list[dict],
    grid: Optional[object] = None,
    error: Optional[str] = None,
) -> None:
    dump_dir = os.getenv("OCR_DEBUG_DUMP_DIR")
    if not dump_dir:
        return
    try:
        path = Path(dump_dir) / f"ocr_reparse_{order_id}.json"
        raw_text = getattr(extracted, "raw_text", None) if extracted else None
        provider_debug = getattr(extracted, "provider_debug", None) if extracted else None
        data = {
            "order_id": order_id,
            "message_id": message_id,
            "ocr_provider": getattr(extracted, "ocr_provider", None),
            "ocr_error": error,
            "date_strings": getattr(extracted, "date_strings", []) if extracted else [],
            "token_count": len(tokens or []),
            "tokens": tokens,
            "raw_text": raw_text,
            "provider_debug": provider_debug if isinstance(provider_debug, dict) else None,
            "grid": (
                {
                    "table_box": grid.table_box,
                    "column_edges": grid.column_edges,
                    "row_edges": grid.row_edges,
                    "confidence": grid.confidence,
                }
                if grid
                else None
            ),
        }
        path.write_text(json.dumps(data, ensure_ascii=True, indent=2), encoding="utf-8")
        logger.info("Reparse OCR debug dumped", path=str(path))
    except Exception:  # noqa: BLE001
        logger.exception("Failed to dump reparse OCR debug data")
