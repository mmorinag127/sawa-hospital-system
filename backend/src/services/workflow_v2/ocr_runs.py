"""Ocr runs implementation for order_workflow_v2_service."""
from __future__ import annotations
from .commands import Any
from .commands import Order
from .commands import OrderWorkflowState

from . import commands as state
from .commands import (
    FacilityTemplateVersion,
    OcrJob,
    OrderOcrEvidenceRun,
    WORKFLOW_REVISION_CONFLICT,
    _OCR_PREREQUISITE_BLOCKERS,
    _expected_workflow_revision,
    capture_reparse_read_input,
    capture_selected_pdf_receipt,
    captured_evidence_source,
    lock_current_workflow_attempt,
    lock_current_workflow_revision,
    lock_selected_version_input,
    nullcontext,
    ocr_job_service,
    session_scope,
    workflow_ocr_delivery_service,
)
from .commands import (
    _evidence_selection_blocker,
    _finalize_workflow_mutation,
    _get_or_create_workflow,
    _get_order_or_error,
    _get_order_service_module,
    _get_workflow,
    _new_id,
    _normalize_id,
    _now,
    _resolve_evidence_template_version,
    _serialize_ocr_job,
    _serialize_workflow,
    _workflow_meta,
    _workflow_meta_has_confirmed_context,
    _workflow_revision,
    _write_workflow_meta,
    workflow_command,
)
from .projection import (
    _apply_template_lineage_blocker,
    _ensure_ocr_job_lineage,
    _require_workflow_template_version_from_context,
    _workflow_meta_has_resolved_template,
)


def _ocr_prerequisite_headline(error: str) -> str:
    if error in {"menu_entries_missing", "monthly_menu_object_missing", "monthly_menu_lookup_failed"}:
        return "対象週の月次メニューが未登録です。メニューを登録してからOCRを実行してください"
    if error == "monthly_menu_facility_scope_missing":
        return "対象施設の月次メニュー差分が未登録です。メニュー設定を確認してください"
    if error == "week_unresolved":
        return "週次が未確定です。Step1で週次を確定してください"
    return "OCR前提条件が未解決です。Step1の施設・週次・メニュー設定を確認してください"



def _hakodate_weekly_menu_base_sheet_error(session: Any, order: Order) -> str | None:
    try:
        order_service = _get_order_service_module()
        captured = capture_reparse_read_input(session, order)
        sheet, error = order_service._build_hakodate_weekly_menu_base_sheet(order.id, processing_read_input=captured)
    except ValueError as exc:
        return str(exc).strip() or "ocr_prerequisite_check_failed"
    except Exception:
        return "ocr_prerequisite_check_failed"
    if error:
        return str(error).strip() or "weekly_menu_sheet_missing"
    if not isinstance(sheet, dict):
        return "weekly_menu_sheet_missing"
    return None



def _is_prerequisite_failure_job(job: OcrJob | None) -> bool:
    if job is None:
        return False
    error_message = _normalize_id(job.error_message)
    metrics = job.metrics if isinstance(job.metrics, dict) else {}
    metric_error = _normalize_id(metrics.get("error"))
    haystack = f"{error_message} {metric_error}"
    if "hakodate_best_method_draft_sheet_missing" in haystack:
        return True
    return any(code in haystack for code in _OCR_PREREQUISITE_BLOCKERS)



def _refresh_ocr_prerequisite_state(
    session: Any,
    order: Order,
    row: OrderWorkflowState,
) -> str | None:
    meta = _workflow_meta(row)
    if not _workflow_meta_has_confirmed_context(meta) or not _workflow_meta_has_resolved_template(meta):
        return
    if row.primary_action not in {"run_ocr", "wait_ocr"} and row.state not in {
        "context_confirmed",
        "ocr_blocked",
        "ocr_failed",
    }:
        return
    if row.state == "ocr_running" or row.primary_action == "wait_ocr":
        return

    blocker = _hakodate_weekly_menu_base_sheet_error(session, order)
    current_blockers = [
        _normalize_id(item)
        for item in (row.blockers_json or [])
        if _normalize_id(item)
    ]
    ocr_job_id = _normalize_id(meta.get("ocr_job_id"))
    ocr_job = session.get(OcrJob, ocr_job_id) if ocr_job_id else None
    if blocker:
        row.state = "ocr_blocked"
        row.headline = _ocr_prerequisite_headline(blocker)
        row.primary_action = "run_ocr"
        row.blockers_json = [blocker]
        row.warnings_json = []
        row.last_transition_at = _now()
        return blocker

    if row.state == "ocr_blocked" or any(item in _OCR_PREREQUISITE_BLOCKERS for item in current_blockers) or (
        row.state == "ocr_failed" and _is_prerequisite_failure_job(ocr_job)
    ):
        row.state = "context_confirmed"
        row.headline = "施設・週次・テンプレートが確定しました"
        row.primary_action = "run_ocr"
        row.blockers_json = [
            item
            for item in current_blockers
            if item not in _OCR_PREREQUISITE_BLOCKERS and item != "hakodate_live_rerun_failed"
        ]
        row.warnings_json = []
        row.last_transition_at = _now()



@workflow_command
def ensure_ocr_prerequisites(order_id: str) -> tuple[dict[str, Any] | None, str | None]:
    with session_scope() as session:
        order, error = _get_order_or_error(session, order_id)
        if error:
            return None, error
        existing_workflow = _get_workflow(session, order.id)
        row = existing_workflow or _get_or_create_workflow(session, order.id)
        meta = _workflow_meta(row)
        if not _workflow_meta_has_confirmed_context(meta):
            return None, "context_not_confirmed"
        if not _workflow_meta_has_resolved_template(meta):
            _apply_template_lineage_blocker(row, "template_version_required")
            return _serialize_workflow(row), "template_version_required"
        _, template_error = _require_workflow_template_version_from_context(
            session, order=order, workflow=row, meta=meta,
        )
        if template_error:
            _apply_template_lineage_blocker(row, template_error)
            return _serialize_workflow(row), template_error
        prerequisite_error = _refresh_ocr_prerequisite_state(session, order, row)
        revision_error = _finalize_workflow_mutation(session, row)
        if revision_error:
            return _serialize_workflow(row), revision_error
        blockers = [
            _normalize_id(item)
            for item in (row.blockers_json or [])
            if _normalize_id(item)
        ]
        ocr_job_id = _normalize_id(meta.get("ocr_job_id"))
        ocr_job = session.get(OcrJob, ocr_job_id) if ocr_job_id else None
        prerequisite_blocker = prerequisite_error or next(
            (item for item in blockers if item in _OCR_PREREQUISITE_BLOCKERS),
            None,
        )
        if prerequisite_blocker:
            return _serialize_workflow(row, ocr_job=ocr_job), prerequisite_blocker
        return _serialize_workflow(row, ocr_job=ocr_job), None



@workflow_command
def mark_ocr_run_queued(
    order_id: str,
    job_id: str,
    *,
    input_reference: str | None = None,
    request_mode: str | None = None,
    job_metrics: dict[str, Any] | None = None,
    delivery_selected_document_id: str | None = None,
    stale_action: str = "retry",
    force: bool = False,
) -> tuple[dict[str, Any] | None, str | None]:
    normalized_job_id = _normalize_id(job_id)
    if not normalized_job_id:
        return None, "ocr_job_id_required"

    if not isinstance(input_reference, str) or not input_reference:
        return None, "workflow_ocr_delivery_input_reference_required"

    with session_scope() as session:
        order, error = _get_order_or_error(session, order_id)
        if error:
            return None, error
        workflow = _get_or_create_workflow(session, order.id)
        if not lock_current_workflow_revision(
            session,
            order_id=order.id,
            expected_workflow_revision=_expected_workflow_revision.get(),
        ):
            return _serialize_workflow(workflow), WORKFLOW_REVISION_CONFLICT
        from src.services.initial_saved_import_service import prepare_new_ocr_selection
        try:
            prepare_new_ocr_selection(session, order, workflow)
        except ValueError as exc:
            session.rollback()
            return None, str(exc)
        meta = _workflow_meta(workflow)

        def finalize_queue_blocker(blocker: str, job: OcrJob | None = None, *, prerequisite: bool = False, invalidate_sources: bool = True) -> tuple[dict[str, Any], str | None]:
            if prerequisite:
                workflow.state = "ocr_blocked"
            else:
                _apply_template_lineage_blocker(workflow, blocker, invalidate_sources=invalidate_sources)
            _write_workflow_meta(workflow, meta)
            revision_error = _finalize_workflow_mutation(session, workflow)
            if revision_error:
                return _serialize_workflow(workflow, ocr_job=job), revision_error
            if job is not None:
                terminal_metrics = dict(job.metrics or {})
                terminal_metrics["workflow_completion_revision"] = _workflow_revision(workflow)
                terminal_metrics["workflow_result_revision"] = _workflow_revision(workflow)
                terminal_metrics["workflow_blocker"] = blocker
                job.metrics = terminal_metrics
                job.status = "failed"
                job.error_message = blocker
                session.flush()
            return _serialize_workflow(workflow, ocr_job=job), blocker

        ocr_job, owner_error = ocr_job_service.lock_workflow_reparse_job(
            session, job_id=normalized_job_id, order_id=order.id,
        )
        if owner_error:
            return finalize_queue_blocker(owner_error, invalidate_sources=False)

        if not _workflow_meta_has_confirmed_context(meta):
            return None, "context_not_confirmed"
        if not _workflow_meta_has_resolved_template(meta):
            return finalize_queue_blocker("template_version_required")
        template_version_id, template_error = _require_workflow_template_version_from_context(
            session,
            order=order,
            workflow=workflow,
            meta=meta,
        )
        if template_error:
            return finalize_queue_blocker(template_error)
        template_version = session.get(FacilityTemplateVersion, template_version_id) if template_version_id else None
        if template_version is None:
            return finalize_queue_blocker("facility_template_unresolved")
        prerequisite_error = _refresh_ocr_prerequisite_state(session, order, workflow)
        blockers = [
            _normalize_id(item)
            for item in (workflow.blockers_json or [])
            if _normalize_id(item)
        ]
        prerequisite_blocker = prerequisite_error or next(
            (item for item in blockers if item in _OCR_PREREQUISITE_BLOCKERS),
            None,
        )
        if prerequisite_blocker:
            return finalize_queue_blocker(prerequisite_blocker, prerequisite=True)
        workflow_attempt_id = _new_id("OCA") if input_reference is not None else None
        delivery_request_identity: dict[str, Any] | None = None
        if input_reference is not None:
            reservation_metrics = dict(job_metrics or {})
            try:
                reservation_metrics["reparse_read_input"] = capture_reparse_read_input(session, order)
            except ValueError as exc:
                return finalize_queue_blocker(str(exc))
            captured_order = reservation_metrics["reparse_read_input"].get("order") or {}
            if _normalize_id(captured_order.get("template_version_id")) != template_version_id:
                return finalize_queue_blocker("template_version_mismatch")
            selected_input = reservation_metrics.get("selected_version_input")
            if delivery_selected_document_id and selected_input is None:
                return finalize_queue_blocker("selected_document_input_missing")
            if selected_input is not None and (
                selected_input.get("storage_uri") != input_reference
                or not lock_selected_version_input(session, order.id, selected_input)
            ):
                return finalize_queue_blocker("selected_document_input_changed")
            try:
                reservation_metrics["selected_pdf_receipt"] = capture_selected_pdf_receipt(session, order, selected_input, input_reference)
            except ValueError as exc:
                return finalize_queue_blocker(str(exc))
            captured_document_id = reservation_metrics["selected_pdf_receipt"]["document_id"]
            if any(value is not None and value != captured_document_id for value in (
                reservation_metrics.get("selected_document_id"), delivery_selected_document_id,
            )):
                return finalize_queue_blocker("selected_document_input_changed")
            reservation_metrics["selected_document_id"] = captured_document_id
            reservation_metrics["job_id"] = normalized_job_id
            if request_mode not in {"ocr_reparse", "llm_reparse", "ocr_rerun"}:
                raise ValueError("workflow_ocr_delivery_request_mode_unknown")
            reservation_metrics["request_mode"] = request_mode
            reservation_metrics["status"] = "running"
            reservation_metrics["workflow_attempt_id"] = workflow_attempt_id
            selected_evidence = session.get(OrderOcrEvidenceRun, workflow.evidence_run_id) if workflow.evidence_run_id else None
            reservation_metrics["first_pass_source"] = (
                captured_evidence_source(order.id, {column.key: getattr(selected_evidence, column.key) for column in selected_evidence.__table__.columns})
                if selected_evidence is not None else None
            )
            delivery_request_identity = {
                "reparse_read_input": reservation_metrics["reparse_read_input"],
                "selected_version_input": selected_input,
                "selected_document_id": delivery_selected_document_id,
                "first_pass_source": reservation_metrics["first_pass_source"],
                "request_parameters": {
                    **({"fax_rotation_degrees": reservation_metrics["fax_rotation_degrees"]}
                       if "fax_rotation_degrees" in reservation_metrics else {}),
                    "request_mode": reservation_metrics["request_mode"],
                    "reparse_ocr_prompt": reservation_metrics.get("reparse_ocr_prompt"),
                    "reparse_prompt_preset": reservation_metrics.get("reparse_prompt_preset"),
                    "reparse_requested_provider": reservation_metrics.get("reparse_requested_provider"),
                    "reparse_ocr_model": reservation_metrics.get("reparse_ocr_model"),
                    "reparse_llm_assist": reservation_metrics.get("reparse_llm_assist"),
                },
            }
            ocr_job, reservation_error = ocr_job_service.reserve_workflow_reparse_job(
                session,
                job_id=normalized_job_id,
                order_id=order.id,
                input_reference=input_reference,
                template_version_id=template_version.id,
                metrics=reservation_metrics,
                stale_action=stale_action,
                force=force,
            )
            if reservation_error:
                return _serialize_workflow(workflow, ocr_job=ocr_job), reservation_error
        lineage_error = _ensure_ocr_job_lineage(
            ocr_job,
            order_id=order.id,
            template_version_id=template_version.id,
        )
        if lineage_error:
            return finalize_queue_blocker(lineage_error, ocr_job)
        # A rerun creates a candidate. Existing operator work is not replaced
        # until the operator explicitly selects the new evidence.
        workflow.template_version_id = template_version.id
        session.flush()
        workflow.state = "ocr_running"
        workflow.headline = "OCR処理を実行中です"
        workflow.primary_action = "wait_ocr"
        workflow.blockers_json = []
        workflow.warnings_json = []
        workflow.last_transition_at = _now()
        meta["ocr_job_id"] = normalized_job_id
        if workflow_attempt_id is not None:
            meta["ocr_job_attempt_id"] = workflow_attempt_id
        meta["template_version_id"] = template_version.id
        meta["template_version_digest"] = template_version.template_digest
        _write_workflow_meta(workflow, meta)
        revision_error = _finalize_workflow_mutation(session, workflow)
        if revision_error:
            return _serialize_workflow(workflow, ocr_job=ocr_job), revision_error
        delivery_payload = None
        if input_reference is not None and ocr_job is not None:
            # The workflow may have flushed while clearing old evidence/drafts.
            # Persist the actual final CAS revision without touching workflow again.
            queued_metrics = dict(ocr_job.metrics or {})
            queued_metrics["workflow_completion_revision"] = _workflow_revision(workflow)
            from src.services.initial_saved_import_service import capture_queued_processing_input
            try:
                queued_metrics["reparse_read_input"] = capture_queued_processing_input(
                    session, order.id, queued_metrics["reparse_read_input"],
                )
            except ValueError as exc:
                session.rollback()
                return None, str(exc)
            delivery_request_identity["reparse_read_input"] = queued_metrics["reparse_read_input"]
            ocr_job.metrics = queued_metrics
            session.flush()
            delivery = workflow_ocr_delivery_service.create_intent_in_session(
                session,
                order_id=order.id,
                job_id=normalized_job_id,
                workflow_attempt_id=workflow_attempt_id or "",
                workflow_revision=_workflow_revision(workflow),
                request_mode=queued_metrics.get("request_mode") or "",
                selected_pdf_receipt=queued_metrics.get("selected_pdf_receipt") or {},
                request_identity=delivery_request_identity or {},
            )
            delivery_payload = {
                "id": delivery.id,
                "generation": delivery.delivery_generation,
            }
        return {
            "workflow": _serialize_workflow(workflow, ocr_job=ocr_job),
            "ocr_job": _serialize_ocr_job(ocr_job),
            "delivery": delivery_payload,
        }, None



@workflow_command
def mark_ocr_run_completed(
    order_id: str,
    *,
    job_id: str,
    evidence_run_id: str | None = None,
    error: str | None = None,
    workflow_attempt_id: str | None = None,
    write_session: Any = None,
) -> tuple[dict[str, Any] | None, str | None]:
    normalized_job_id = _normalize_id(job_id)
    if not normalized_job_id:
        return None, "ocr_job_id_required"
    normalized_evidence_run_id = _normalize_id(evidence_run_id)
    normalized_error = _normalize_id(error)

    with (nullcontext(write_session) if write_session is not None else session_scope()) as session:
        order, order_error = _get_order_or_error(session, order_id)
        if order_error:
            return None, order_error
        workflow = _get_or_create_workflow(session, order.id)
        meta = _workflow_meta(workflow)
        if not workflow_attempt_id or meta.get("ocr_job_attempt_id") != workflow_attempt_id:
            return _serialize_workflow(workflow), WORKFLOW_REVISION_CONFLICT
        ocr_job = session.get(OcrJob, normalized_job_id)
        if ocr_job is None:
            return _serialize_workflow(workflow), "ocr_job_not_found"
        if not lock_current_workflow_attempt(
            session,
            job_id=normalized_job_id,
            workflow_attempt_id=workflow_attempt_id,
            order_id=order.id,
            expected_workflow_revision=_expected_workflow_revision.get(),
            source_failure=normalized_error,
        ):
            return _serialize_workflow(workflow, ocr_job=ocr_job), WORKFLOW_REVISION_CONFLICT

        def stop_with_blocker(blocker: str) -> tuple[dict[str, Any], str | None]:
            _apply_template_lineage_blocker(workflow, blocker)
            _write_workflow_meta(workflow, meta)
            revision_error = _finalize_workflow_mutation(session, workflow)
            if revision_error:
                return _serialize_workflow(workflow, ocr_job=ocr_job), revision_error
            completion_metrics = dict(ocr_job.metrics or {})
            completion_metrics["workflow_completion_revision"] = _workflow_revision(workflow)
            completion_metrics["workflow_result_revision"] = _workflow_revision(workflow)
            completion_metrics["workflow_blocker"] = blocker
            ocr_job.metrics = completion_metrics
            ocr_job.status = "failed"
            ocr_job.error_message = blocker
            session.flush()
            return _serialize_workflow(workflow, ocr_job=ocr_job), blocker

        if not _workflow_meta_has_confirmed_context(meta):
            return stop_with_blocker("context_not_confirmed")
        if not _workflow_meta_has_resolved_template(meta):
            return stop_with_blocker("template_version_required")
        workflow_template_version_id, template_error = _require_workflow_template_version_from_context(
            session,
            order=order,
            workflow=workflow,
            meta=meta,
        )
        if template_error:
            return stop_with_blocker(template_error)
        if not isinstance(ocr_job.metrics, dict) or ocr_job.metrics.get("workflow_attempt_id") != workflow_attempt_id:
            return _serialize_workflow(workflow), WORKFLOW_REVISION_CONFLICT
        lineage_error = _ensure_ocr_job_lineage(
            ocr_job,
            order_id=order.id,
            template_version_id=workflow_template_version_id or "",
        )
        if lineage_error:
            return stop_with_blocker(lineage_error)
        if not normalized_error and not normalized_evidence_run_id:
            return stop_with_blocker("ocr_result_required")
        if normalized_evidence_run_id:
            evidence = session.get(OrderOcrEvidenceRun, normalized_evidence_run_id)
            if evidence is None or evidence.order_id != order.id:
                return stop_with_blocker("template_version_mismatch")
            execution = (evidence.payload_json or {}).get("_ocr_execution")
            if (
                not isinstance(execution, dict)
                or execution.get("job_id") != normalized_job_id
                or execution.get("workflow_attempt_id") != workflow_attempt_id
                or execution.get("workflow_revision") != _expected_workflow_revision.get()
                or execution.get("evidence_run_id") != evidence.id
            ):
                return stop_with_blocker("ocr_result_execution_lineage_mismatch")
            selection_blocker = _evidence_selection_blocker(evidence)
            if not normalized_error and selection_blocker:
                return stop_with_blocker(selection_blocker)
            _evidence_template_version_id, template_error = _resolve_evidence_template_version(
                evidence,
                workflow,
                meta,
                required_template_version_id=workflow_template_version_id,
            )
            if template_error:
                return stop_with_blocker(template_error)
        if normalized_error:
            from src.services.ocr_row_recovery_service import failure_details
            geometry_review = failure_details(normalized_error)
            workflow.state = "ocr_failed"
            detail = _normalize_id((ocr_job.metrics or {}).get("error_detail")) or normalized_error
            workflow.headline = geometry_review["error_user_message"] if geometry_review else f"OCR停止: {detail}"
            workflow.primary_action = geometry_review["recovery_action"] if geometry_review else "run_ocr"
            workflow.blockers_json = [normalized_error]
            workflow.warnings_json = []
        else:
            workflow.state = "ocr_completed"
            workflow.headline = "OCR結果が作成されました。正解OCRを一つ選択してください"
            workflow.primary_action = "select_ocr"
            workflow.blockers_json = []
            workflow.warnings_json = []
        workflow.template_version_id = workflow_template_version_id or workflow.template_version_id
        workflow.last_transition_at = _now()
        meta["ocr_job_id"] = normalized_job_id
        meta["latest_ocr_result_id"] = normalized_evidence_run_id or None
        meta["latest_ocr_error"] = normalized_error or None
        _write_workflow_meta(workflow, meta)
        revision_error = _finalize_workflow_mutation(session, workflow)
        if revision_error:
            return _serialize_workflow(workflow, ocr_job=ocr_job), revision_error
        completion_metrics = dict(ocr_job.metrics or {})
        completion_metrics["workflow_completion_revision"] = _workflow_revision(workflow)
        completion_metrics["workflow_result_revision"] = _workflow_revision(workflow)
        ocr_job.metrics = completion_metrics
        ocr_job.status = "failed" if normalized_error else "done"
        ocr_job.error_message = normalized_error or None
        session.flush()
        return _serialize_workflow(workflow, ocr_job=ocr_job), None
