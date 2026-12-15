"""Sheet implementation for order_workflow_v2_service."""
from __future__ import annotations

import hashlib
from collections import OrderedDict
from threading import Lock

from .commands import Any
from .commands import Order
from .commands import OrderWorkflowState

from . import commands as state
from .commands import (
    CanonicalStoreError,
    OrderConfirmedSnapshot,
    OrderOcrEvidenceRun,
    OrderSheetDraft,
    SHEET_AUTO_EDIT_JOB_META_KEY,
    WORKFLOW_REVISION_CONFLICT,
    WORKFLOW_REVISION_REQUIRED,
    _expected_workflow_revision,
    _runtime_setting,
    base64,
    copy,
    datetime,
    json,
    ocr_evidence_service,
    order_output_artifact_service,
    render_pdf_to_png_bytes,
    session_scope,
    verify_selected_pdf_receipt,
    workflow_v2_sheet_review_service,
)
from .commands import (
    _clear_pre_save_checks,
    _facility_config_with_expanded_cell_mode,
    _finalize_workflow_mutation,
    _get_or_create_workflow,
    _get_order_or_error,
    _get_order_service_module,
    _get_workflow,
    _get_workflow_readonly,
    _new_id,
    _normalize_expanded_cell_copy_mode,
    _normalize_id,
    _now,
    _pre_save_checks_completed,
    _pre_save_status_for_sheet,
    _remove_first_matching_sheet_anomaly_warning,
    _require_existing_workflow_template_version,
    _require_workflow_revision,
    _resolve_evidence_template_version,
    _selected_workflow_template_error,
    _serialize_datetime,
    _serialize_uninitialized_workflow,
    _serialize_workflow,
    _set_pre_save_check,
    _stable_json_hash,
    _workflow_meta,
    _workflow_pre_save_checks,
    _workflow_revision,
    _write_workflow_meta,
    workflow_command,
)
from .projection import (
    _finalize_workflow_blocker,
    _require_workflow_template_version_from_context,
    _workflow_v2_projection_context_error,
)
from .context import (
    _clear_downstream_references_before_delete,
    _delete_materialized_downstream_rows_for_order,
)
from .ocr_selection import (
    _align_hakodate_sheet_payload_for_workflow,
    _compact_target_cell_map_for_sheet,
)


@workflow_command
def save_sheet(
    *,
    order_id: str,
    sheet: dict[str, Any],
    edited_by: str | None = None,
    require_pre_save_checks: bool = False,
) -> tuple[dict[str, Any] | None, str | None]:
    if not isinstance(sheet, dict):
        return None, "sheet_required"
    from src.services.sheet_quantity_value_service import editable_sheet
    sheet = editable_sheet(sheet)
    sheet_hash = _stable_json_hash(sheet)

    with session_scope() as session:
        order, error = _get_order_or_error(session, order_id)
        if error:
            return None, error
        workflow = _get_or_create_workflow(session, order.id)
        if not workflow.evidence_run_id:
            return None, "selected_ocr_required"
        evidence = session.get(OrderOcrEvidenceRun, workflow.evidence_run_id)
        if evidence is None or evidence.order_id != order.id:
            return None, "selected_ocr_missing"
        workflow_meta = _workflow_meta(workflow)
        if require_pre_save_checks and not _pre_save_checks_completed(workflow_meta):
            return None, "sheet_pre_save_checks_required"
        from src.services.initial_saved_import_service import get_binding
        imported = get_binding(session, order.id)
        context_error = None if imported is not None else _workflow_v2_projection_context_error(workflow_meta)
        if context_error:
            revision_error = _finalize_workflow_blocker(session, workflow, context_error)
            return _serialize_workflow(workflow), revision_error or context_error
        workflow_template_version_id, template_error = _require_workflow_template_version_from_context(
            session,
            order=order,
            workflow=workflow,
            meta=workflow_meta,
        )
        if template_error:
            revision_error = _finalize_workflow_blocker(session, workflow, template_error)
            return _serialize_workflow(workflow), revision_error or template_error
        evidence_template_version_id, template_error = _resolve_evidence_template_version(
            evidence,
            workflow,
            workflow_meta,
            required_template_version_id=workflow_template_version_id,
        )
        if template_error:
            revision_error = _finalize_workflow_blocker(session, workflow, template_error)
            return _serialize_workflow(workflow), revision_error or template_error
        resolved_template_version_id = evidence_template_version_id or workflow_template_version_id or None
        workflow.draft_id = None
        workflow.confirmed_snapshot_id = None
        session.flush()
        _delete_downstream_after_sheet_change(session, order.id)
        draft = OrderSheetDraft(
            id=_new_id("ODS"),
            order_id=order.id,
            template_version_id=resolved_template_version_id,
            base_evidence_run_id=evidence.id,
            base_template_resolution_id=workflow_meta.get("template_id"),
            base_menu_snapshot_id=None,
            draft_sheet_json=dict(sheet),
            draft_state="saved",
            blockers_json=[],
            warnings_json=[],
            latest_patch_candidate_id=None,
            edited_by=_normalize_id(edited_by) or None,
            edited_at=_now(),
            created_at=_now(),
        )
        session.add(draft)
        workflow.draft_id = draft.id
        workflow.template_version_id = draft.template_version_id
        workflow.confirmed_snapshot_id = None
        workflow.state = "sheet_saved"
        workflow.headline = "シートが保存されました"
        workflow.primary_action = "run_bagging"
        workflow.blockers_json = []
        workflow.warnings_json = []
        workflow.last_transition_at = _now()
        meta = _workflow_meta(workflow)
        meta["template_version_id"] = draft.template_version_id
        meta["bagging_result_id"] = None
        meta["output_bundle_id"] = None
        _clear_pre_save_checks(meta)
        _write_workflow_meta(workflow, meta)
        revision_error = _finalize_workflow_mutation(session, workflow)
        if revision_error:
            return _serialize_workflow(workflow), revision_error
        return {
            "workflow": _serialize_workflow(workflow),
            "saved_sheet": _serialize_saved_sheet(draft),
            "pre_save_status": _pre_save_status_for_sheet(meta, sheet_hash),
        }, None



@workflow_command
def confirm_sheet_review(
    *,
    order_id: str,
    sheet: dict[str, Any],
) -> tuple[dict[str, Any] | None, str | None]:
    if not isinstance(sheet, dict):
        return None, "sheet_required"
    from src.services.sheet_quantity_value_service import editable_sheet
    sheet = editable_sheet(sheet)
    sheet_hash = _stable_json_hash(sheet)
    with session_scope() as session:
        order, error = _get_order_or_error(session, order_id)
        if error:
            return None, error
        workflow = _get_or_create_workflow(session, order.id)
        if not workflow.evidence_run_id:
            return None, "selected_ocr_required"
        meta = _workflow_meta(workflow)
        _, template_error = _require_existing_workflow_template_version(
            session, order=order, workflow=workflow, meta=meta,
        )
        if template_error:
            return None, template_error
        _set_pre_save_check(meta, "sheet_review", sheet_hash=sheet_hash)
        _write_workflow_meta(workflow, meta)
        revision_error = _finalize_workflow_mutation(session, workflow)
        if revision_error:
            return {"workflow": _serialize_workflow(workflow)}, revision_error
        return {
            "workflow": _serialize_workflow(workflow),
            "pre_save_checks": _workflow_pre_save_checks(meta),
            "pre_save_status": _pre_save_status_for_sheet(meta, sheet_hash),
        }, None



def get_sheet_pre_save_status(
    *,
    order_id: str,
    sheet: dict[str, Any],
) -> tuple[dict[str, Any] | None, str | None]:
    if not isinstance(sheet, dict):
        return None, "sheet_required"
    sheet_hash = _stable_json_hash(sheet)
    with session_scope() as session, session.no_autoflush:
        order, error = _get_order_or_error(session, order_id)
        if error:
            return None, error
        workflow = _get_workflow_readonly(session, order.id)
        if workflow is None:
            return {
                "workflow": _serialize_uninitialized_workflow(order),
                "pre_save_checks": {},
                "pre_save_status": _pre_save_status_for_sheet({}, sheet_hash),
            }, None
        meta = _workflow_meta(workflow)
        template_error = _selected_workflow_template_error(session, order, workflow)
        if template_error:
            return None, template_error
        service = _get_order_service_module()
        try:
            configured = service._capture_selected_order_config(session, order, read_only=True)
            quantity_issues = service._materialization_quantity_cell_issues(
                fields=sheet.get("fields"), rows_payload=sheet.get("rows"),
                template=configured["facility"]["fax_template"],
            )
            materialization = {"quantity_ready": not quantity_issues, "cell_issues": quantity_issues}
        except ValueError as exc:
            materialization = {"quantity_ready": False, "cell_issues": [], "error": str(exc)}
        return {
            "workflow": _serialize_workflow(workflow),
            "pre_save_checks": _workflow_pre_save_checks(meta),
            "pre_save_status": _pre_save_status_for_sheet(meta, sheet_hash),
            "materialization": materialization,
        }, None



def propose_sheet_auto_edit(
    *,
    order_id: str,
    sheet: dict[str, Any] | None = None,
    model: str | None = None,
    use_llm: bool = True,
    expected_revision: int | None = None,
    start_input: dict[str, Any] | None = None,
) -> tuple[dict[str, Any] | None, str | None]:
    if type(expected_revision) is not int or expected_revision < 0:
        return None, WORKFLOW_REVISION_REQUIRED
    with session_scope() as session:
        workflow = _get_workflow_readonly(session, order_id)
        if workflow is None:
            return None, "workflow_not_initialized"
        if _workflow_revision(workflow) != expected_revision:
            return None, WORKFLOW_REVISION_CONFLICT
        order, error = _get_order_or_error(session, order_id)
        if error:
            return None, error
        _, template_error = _require_existing_workflow_template_version(
            session, order=order, workflow=workflow, meta=_workflow_meta(workflow),
        )
        if template_error:
            return None, template_error
    service = _get_order_service_module()
    if start_input is None:
        try:
            start_input = service._capture_synchronous_cache_write_input(order_id)
        except ValueError as exc:
            return None, str(exc)
    if not isinstance(start_input, dict):
        return None, "sheet_auto_edit_start_input_missing"
    if start_input.get("workflow_revision") != expected_revision:
        return None, WORKFLOW_REVISION_CONFLICT
    with session_scope() as session:
        if not service._synchronous_cache_write_fence(session, order_id, start_input):
            return None, WORKFLOW_REVISION_CONFLICT
        order, error = _get_order_or_error(session, order_id)
        if error:
            return None, error
        workflow = _get_workflow(session, order.id)
        review_sheet = sheet if isinstance(sheet, dict) else None
        if review_sheet is None and workflow is not None and workflow.draft_id:
            draft = session.get(OrderSheetDraft, workflow.draft_id)
            if draft is not None and draft.order_id == order.id and isinstance(draft.draft_sheet_json, dict):
                review_sheet = dict(draft.draft_sheet_json)
        if review_sheet is None:
            return None, "sheet_required"
        document_uri = str(order.document_uri or "").strip()
    fax_image_png_base64, fax_image_meta = _render_order_fax_page_for_ai(
        document_uri, selected_pdf_receipt=start_input["selected_pdf_receipt"],
    )
    if fax_image_meta.get("status") != "attached":
        return None, str(fax_image_meta.get("error") or "document_render_failed")
    result = workflow_v2_sheet_review_service.propose_auto_sheet_edits(
        sheet=review_sheet,
        evidence_payload=None,
        model=model,
        use_llm=use_llm,
        fax_image_png_base64=fax_image_png_base64,
        fax_image_meta=fax_image_meta,
    )
    with session_scope() as session:
        if not service._synchronous_cache_write_fence(session, order_id, start_input):
            return None, WORKFLOW_REVISION_CONFLICT
    return result, None



@workflow_command
def start_sheet_auto_edit_job(
    *,
    order_id: str,
    sheet: dict[str, Any] | None = None,
    model: str | None = None,
    use_llm: bool = True,
) -> tuple[dict[str, Any] | None, str | None]:
    if not isinstance(sheet, dict):
        return None, "sheet_required"
    with session_scope() as session:
        workflow = _get_workflow_readonly(session, order_id)
        if workflow is None:
            return None, "workflow_not_initialized"
        if _workflow_revision(workflow) != _expected_workflow_revision.get():
            return None, WORKFLOW_REVISION_CONFLICT
        order, error = _get_order_or_error(session, order_id)
        if error:
            return None, error
        _, template_error = _require_existing_workflow_template_version(
            session, order=order, workflow=workflow, meta=_workflow_meta(workflow),
        )
        if template_error:
            return None, template_error
    service = _get_order_service_module()
    try:
        start_input = service._capture_synchronous_cache_write_input(order_id)
    except ValueError as exc:
        return None, str(exc)
    if not isinstance(start_input, dict):
        return None, "sheet_auto_edit_start_input_missing"
    job_id = _new_id("SAE")
    now = _now().isoformat()
    sheet_hash = _stable_json_hash(sheet)
    job = {
        "job_id": job_id,
        "order_id": order_id,
        "status": "running",
        "started_at": now,
        "updated_at": now,
        "finished_at": None,
        "error": None,
        "request": {
            "model": model,
            "use_llm": bool(use_llm),
            "sheet_hash": sheet_hash,
        },
        "result": None,
    }
    with session_scope() as session:
        if not service._synchronous_cache_write_fence(session, order_id, start_input):
            return None, WORKFLOW_REVISION_CONFLICT
        order, error = _get_order_or_error(session, order_id)
        if error:
            return None, error
        workflow = _get_workflow(session, order.id)
        if workflow is None:
            return None, "workflow_not_found"
        meta = _workflow_meta(workflow)
        job["workflow_completion_revision"] = _workflow_revision(workflow) + 1
        start_input["workflow_revision"] = job["workflow_completion_revision"]
        job["start_input"] = json.loads(json.dumps({
            key: value.isoformat() if isinstance(value, datetime) else value
            for key, value in start_input.items() if key not in {"evidence", "draft"}
        }, default=lambda value: value.isoformat()))
        meta[SHEET_AUTO_EDIT_JOB_META_KEY] = job
        _write_workflow_meta(workflow, meta)
        revision_error = _finalize_workflow_mutation(session, workflow)
        if revision_error:
            return {"workflow": _serialize_workflow(workflow)}, revision_error
        return {
            "workflow": _serialize_workflow(workflow),
            "job": _serialize_sheet_auto_edit_job(job),
        }, None



def run_sheet_auto_edit_job(
    *,
    order_id: str,
    job_id: str,
    sheet: dict[str, Any] | None = None,
    model: str | None = None,
    use_llm: bool = True,
    expected_revision: int | None,
) -> None:
    with session_scope() as session:
        workflow = _get_workflow(session, order_id)
        existing = _workflow_meta(workflow).get(SHEET_AUTO_EDIT_JOB_META_KEY) if workflow else None
        if not isinstance(existing, dict) or existing.get("job_id") != job_id:
            return
        start_input = copy.deepcopy(existing.get("start_input"))
        request = existing.get("request")
        if not isinstance(request, dict) or request.get("sheet_hash") != _stable_json_hash(sheet) or request.get("model") != model or request.get("use_llm") != bool(use_llm):
            return
    if not isinstance(start_input, dict) or start_input.get("workflow_revision") != expected_revision:
        return
    for key in ("order_lines_updated_at", "cache_updated_at"):
        if isinstance(start_input.get(key), str):
            start_input[key] = datetime.fromisoformat(start_input[key])
    def _write_job_patch(patch: dict[str, Any]) -> None:
        with session_scope() as session:
            source_failure = patch.get("error") if patch.get("status") == "failed" and patch.get("result") is None else None
            if not _get_order_service_module()._synchronous_cache_write_fence(session, order_id, start_input, source_failure=source_failure):
                return
            order, error = _get_order_or_error(session, order_id)
            if error:
                return
            workflow = _get_workflow(session, order.id)
            if workflow is None:
                return
            revision_error = _require_workflow_revision(session, workflow, expected_revision)
            if revision_error:
                return
            meta = _workflow_meta(workflow)
            existing = meta.get(SHEET_AUTO_EDIT_JOB_META_KEY)
            if not isinstance(existing, dict) or existing.get("job_id") != job_id:
                return
            next_job = dict(existing)
            next_job.update(patch)
            next_job["updated_at"] = _now().isoformat()
            next_job["workflow_result_revision"] = _workflow_revision(workflow) + 1
            meta[SHEET_AUTO_EDIT_JOB_META_KEY] = next_job
            _write_workflow_meta(workflow, meta)
            _finalize_workflow_mutation(session, workflow)

    try:
        result, error = propose_sheet_auto_edit(
            order_id=order_id,
            sheet=sheet,
            model=model,
            use_llm=use_llm,
            expected_revision=expected_revision,
            start_input=start_input,
        )
        if error:
            _write_job_patch(
                {
                    "status": "failed",
                    "finished_at": _now().isoformat(),
                    "error": error,
                    "result": None,
                }
            )
            return
        _write_job_patch(
            {
                "status": "done",
                "finished_at": _now().isoformat(),
                "error": None,
                "result": result if isinstance(result, dict) else {},
            }
        )
    except BaseException as exc:  # noqa: BLE001
        _write_job_patch(
            {
                "status": "failed",
                "finished_at": _now().isoformat(),
                "error": str(exc),
                "result": None,
            }
        )



def get_sheet_auto_edit_job(
    *,
    order_id: str,
    job_id: str | None = None,
) -> tuple[dict[str, Any] | None, str | None]:
    with session_scope() as session, session.no_autoflush:
        order, error = _get_order_or_error(session, order_id)
        if error:
            return None, error
        workflow = _get_workflow_readonly(session, order.id)
        if workflow is None:
            return None, "workflow_not_found"
        template_error = _selected_workflow_template_error(session, order, workflow)
        if template_error:
            return None, template_error
        meta = _workflow_meta(workflow)
        job = meta.get(SHEET_AUTO_EDIT_JOB_META_KEY)
        if not isinstance(job, dict):
            return None, "sheet_auto_edit_job_not_found"
        if job_id and job.get("job_id") != job_id:
            return None, "sheet_auto_edit_job_not_found"
        terminal = job.get("status") in {"done", "failed"}
        expected_revision = (
            job.get("workflow_result_revision") if terminal else job.get("workflow_completion_revision")
        )
        if not isinstance(expected_revision, int) or expected_revision != _workflow_revision(workflow):
            return {
                "job": _serialize_sheet_auto_edit_job(job),
                "diagnostic": {"error": WORKFLOW_REVISION_CONFLICT},
            }, None
        return {
            "job": _serialize_sheet_auto_edit_job(job),
            "result": job.get("result") if isinstance(job.get("result"), dict) else None,
        }, None



def _serialize_sheet_auto_edit_job(job: dict[str, Any]) -> dict[str, Any]:
    return {
        "job_id": job.get("job_id"),
        "order_id": job.get("order_id"),
        "status": job.get("status"),
        "started_at": job.get("started_at"),
        "updated_at": job.get("updated_at"),
        "finished_at": job.get("finished_at"),
        "error": job.get("error"),
        "workflow_completion_revision": job.get("workflow_completion_revision"),
        "workflow_result_revision": job.get("workflow_result_revision"),
        "request": job.get("request") if isinstance(job.get("request"), dict) else {},
    }



def _render_order_fax_page_for_ai(document_uri: str, *, selected_pdf_receipt: dict[str, Any]) -> tuple[str | None, dict[str, Any]]:
    document_uri = str(document_uri or "").strip()
    if not document_uri:
        return None, {"status": "missing_document_uri"}
    try:
        dpi = max(96, min(int(_runtime_setting("WORKFLOW_V2_AI_FAX_DPI", "140")), 220))
    except ValueError:
        dpi = 140
    try:
        max_pixels = max(1_000_000, int(_runtime_setting("WORKFLOW_V2_AI_FAX_MAX_PIXELS", "4500000")))
    except ValueError:
        max_pixels = 4_500_000
    try:
        from src.services.storage_service import load_selected_pdf_bytes
        pdf_bytes = load_selected_pdf_bytes(document_uri, selected_pdf_receipt)
        png_bytes = render_pdf_to_png_bytes(pdf_bytes=pdf_bytes, dpi=dpi, page=1, max_pixels=max_pixels)
    except Exception as exc:  # noqa: BLE001
        return None, {
            "status": "render_failed",
            "document_uri": document_uri,
            "error": str(exc),
        }
    return base64.b64encode(png_bytes).decode("ascii"), {
        "status": "attached",
        "document_uri": document_uri,
        "dpi": dpi,
        "max_pixels": max_pixels,
        "bytes": len(png_bytes),
    }



def _delete_downstream_after_sheet_change(session: Any, order_id: str) -> None:
    _delete_materialized_downstream_rows_for_order(session, order_id)
    _clear_downstream_references_before_delete(session, order_id, clear_evidence=False)
    session.query(OrderConfirmedSnapshot).filter(OrderConfirmedSnapshot.order_id == order_id).delete(synchronize_session=False)
    order_output_artifact_service.delete_artifacts_for_order(session, order_id)
    session.flush()



def _anomaly_review_for_sheet(meta: dict[str, Any], sheet: dict[str, Any] | None):
    from src.services.sheet_quantity_value_service import editable_sheet
    review = meta.get('anomaly_review')
    if not isinstance(review, dict):
        return None
    if sheet is None:
        return copy.deepcopy(review) if (review.get('source') == 'unsaved_sheet'
            and review.get('quantity_value_version') == 1 and review.get('sheet_hash')) else None
    if review.get('sheet_hash') != _stable_json_hash(editable_sheet(sheet)):
        return None
    return copy.deepcopy(review)



def _serialize_saved_sheet(row: OrderSheetDraft) -> dict[str, Any]:
    from src.services.sheet_quantity_value_service import editable_sheet
    return {
        "saved_sheet_id": row.id,
        "order_id": row.order_id,
        "template_version_id": row.template_version_id,
        "source_ocr_result_id": row.base_evidence_run_id,
        "sheet": editable_sheet(row.draft_sheet_json) if isinstance(row.draft_sheet_json, dict) else {},
        "state": row.draft_state,
        "edited_by": row.edited_by,
        "edited_at": _serialize_datetime(row.edited_at),
        "created_at": _serialize_datetime(row.created_at),
    }



def _saved_sheet_with_target_cell_map(
    *,
    order: Order,
    workflow: OrderWorkflowState,
    saved_sheet: OrderSheetDraft,
    evidence_payload: dict[str, Any] | None,
) -> dict[str, Any]:
    serialized = _serialize_saved_sheet(saved_sheet)
    sheet = serialized.get("sheet") if isinstance(serialized.get("sheet"), dict) else {}
    if isinstance(sheet.get("target_cell_map"), list) and sheet.get("target_cell_map"):
        return serialized

    if not isinstance(evidence_payload, dict):
        return serialized

    fields = [str(field or "").strip() for field in (sheet.get("fields") or [])]
    row_count = len(sheet.get("rows") or [])
    if not fields or row_count <= 0:
        return serialized

    meta = _workflow_meta(workflow)
    facility_id = _normalize_id(meta.get("facility_id") or order.facility_code)
    template_id = _normalize_id(meta.get("template_id"))
    if not facility_id:
        return serialized

    source_input = sheet.get("synchronous_write_input")
    if not isinstance(source_input, dict) or not isinstance(source_input.get("configured_input"), dict):
        serialized["projection_error"] = "saved_sheet_source_receipt_missing"
        return serialized
    if source_input.get("evidence_run_id") != saved_sheet.base_evidence_run_id or (source_input.get("evidence") or {}).get("payload_json") != evidence_payload:
        serialized["projection_error"] = "saved_sheet_evidence_lineage_mismatch"
        return serialized
    try:
        _get_order_service_module()._validate_selected_hakodate_artifacts(source_input["evidence"], source_input)
        from src.services.recognition_acceptance_service import payload_for_evidence
        reviewed_payload = payload_for_evidence(source_input["evidence"])
        assignment = _get_order_service_module()._build_hakodate_evidence_assignment_from_payload(  # noqa: SLF001
            order_id=order.id,
            facility_id=facility_id,
            template_id=template_id or None,
            payload=reviewed_payload,
            facility_config=source_input["configured_input"]["facility"],
        )
    except (ValueError, KeyError, TypeError) as exc:
        serialized["projection_error"] = str(exc)
        return serialized
    if not isinstance(assignment, dict):
        return serialized

    target_cells = list(assignment.get("target_cells") or [])
    aligned_sheet = _align_hakodate_sheet_payload_for_workflow(
        _get_order_service_module(),
        sheet,
        target_cells,
    )
    if aligned_sheet is not sheet:
        sheet = aligned_sheet
        fields = [str(field or "").strip() for field in (sheet.get("fields") or [])]
        row_count = len(sheet.get("rows") or [])

    target_cell_map = _compact_target_cell_map_for_sheet(
        target_cells=target_cells,
        fields=fields,
        row_count=row_count,
    )
    if target_cell_map:
        enriched_sheet = dict(sheet)
        enriched_sheet["target_cell_map"] = target_cell_map
        serialized["sheet"] = enriched_sheet
    return serialized



def get_saved_sheet(order_id: str) -> tuple[dict[str, Any] | None, str | None]:
    from src.services.sheet_quantity_value_service import editable_sheet
    with session_scope() as session, session.no_autoflush:
        order, error = _get_order_or_error(session, order_id)
        if error:
            return None, error
        from src.services.initial_saved_import_service import get_binding
        imported = get_binding(session, order_id)
        if imported is not None and imported["snapshot"]["evidence"] is None:
            draft = imported["snapshot"]["draft"]
            return {"saved_sheet_id": draft["id"], "order_id": draft["order_id"],
                    "template_version_id": draft["template_version_id"],
                    "source_ocr_result_id": draft["base_evidence_run_id"],
                    "sheet": editable_sheet(draft["draft_sheet_json"]), "state": draft["draft_state"],
                    "edited_by": draft["edited_by"], "edited_at": draft["edited_at"],
                    "created_at": draft["created_at"]}, None
        workflow = _get_workflow_readonly(session, order.id)
        if workflow is None:
            return None, "workflow_not_initialized"
        if not workflow.draft_id:
            return None, "saved_sheet_missing"
        draft = session.get(OrderSheetDraft, workflow.draft_id)
        if draft is None or draft.order_id != order.id:
            return None, "saved_sheet_missing"
        workflow_template_version_id, template_error = _require_existing_workflow_template_version(
            session, order=order, workflow=workflow, meta=_workflow_meta(workflow),
        )
        if template_error:
            return None, template_error
        draft_template_version_id = _normalize_id(draft.template_version_id)
        if workflow_template_version_id and draft_template_version_id != workflow_template_version_id:
            return None, "saved_sheet_template_mismatch"
        return _serialize_saved_sheet(draft), None



# Only cache the derived view. The selected PDF, evidence artifacts and publication
# fence are checked against live inputs even on a hit. Never cache a draft or a decision.
_projection_lock = Lock()
_projections = OrderedDict()


def _projection_key(order_id, publication_input, pdf_receipt, include_legacy):
    if not publication_input.get("order_exists") or publication_input.get("sheet_source_unavailable"):
        return None
    # Review receipts change the optimistic lock but do not change OCR cells.
    # Keep every other input, including overrides and the authored menu.
    workflow = dict(publication_input["workflow"])
    workflow.pop("revision", None)
    actions = dict(workflow.get("secondary_actions_json") or {})
    meta = dict(actions.get(state.WORKFLOW_V2_META_KEY) or {})
    for field in ("anomaly_review", "anomaly_review_id", "pre_save_checks"):
        meta.pop(field, None)
    actions[state.WORKFLOW_V2_META_KEY] = meta
    workflow["secondary_actions_json"] = actions
    inputs = [order_id, {**publication_input, "workflow_revision": None, "workflow": workflow},
              pdf_receipt, include_legacy]
    # capture_current_sheet_input already normalizes every field to JSON.
    return hashlib.sha256(json.dumps(inputs, sort_keys=True, ensure_ascii=False, allow_nan=False).encode()).digest()


def _versioned_receipt(order_id, inputs, versions, pdf, legacy):
    if not versions or legacy or inputs.get("draft"):
        return None
    compact = dict(inputs)
    for field, table, pk in (("evidence", "order_ocr_evidence_runs", "id"),
                             ("cache", "order_ocr_cache", "order_id"),
                             ("document", "order_documents", "id")):
        version = versions.get(table)
        if (inputs.get(field) or {}).get(pk) != (version or {}).get("id"):
            return None
        compact[field] = version
    return _projection_key(order_id, compact, pdf, False), _artifact_packet(order_id, inputs["evidence"])


def _artifact_packet(order_id, evidence):
    payload = evidence["payload_json"]
    pipeline = payload["hakodate_canonical_pipeline"]
    packet = dict(packet=pipeline["artifact_packet"], outputs=pipeline["outputs"],
                  expected_sheet_cells=pipeline["expected_sheet_cells"], producer_version=pipeline["version"],
                  order_id=order_id, source_receipt=payload["hakodate_repair_source_receipt"])
    return copy.deepcopy(packet)


def _shared_projection(order_id, token=None):
    from src.services import computation_cache as cache
    from src.services.workflow_attempt_guard_service import projection_dependencies, capture_selected_pdf_receipt
    with session_scope() as session:
        if not cache.available(session):
            return None
        current = projection_dependencies(session, order_id)
        if not current:
            return None
        order, error = _get_order_or_error(session, order_id)
        if error:
            return None
        pdf = capture_selected_pdf_receipt(session, order)
        digest = _projection_key(order_id, current, pdf, False)
        if not digest:
            return None
        body = cache.read(session, cache.identity("sheet/v2", order_id, digest.hex()))
    if body is None:
        return None
    value, packet = json.loads(body)
    if token is not None and token != value["projection_token"]:
        return None
    return value, (digest, packet)


def _versioned_match(order_id, receipt, *, expected_revision=None):
    from src.services.workflow_attempt_guard_service import projection_dependencies, capture_selected_pdf_receipt
    from src.services.canonical_ocr_artifact_service import validate_packet
    expected, packet = receipt
    if packet["order_id"] != order_id:
        return False
    with session_scope() as session:
        first = projection_dependencies(session, order_id)
        if not first or (expected_revision is not None and first["workflow_revision"] != expected_revision):
            return False
        order, error = _get_order_or_error(session, order_id)
        if error:
            return False
        pdf = capture_selected_pdf_receipt(session, order)
        if _projection_key(order_id, first, pdf, False) != expected:
            return False
    # Release the DB snapshot while checking files. Catch an intervening write on a fresh read.
    validate_packet(**packet)
    with session_scope() as session:
        current = projection_dependencies(session, order_id)
        if (not current or current["workflow_revision"] != first["workflow_revision"]
                or _projection_key(order_id, current, pdf, False) != expected):
            raise ValueError("current_sheet_input_changed")
        if not verify_selected_pdf_receipt(session, pdf, read_only=True):
            raise ValueError("selected_pdf_input_mismatch")
        return True


def unchanged_projection(order_id, token):
    """Check live inputs without building or returning the sheet again."""
    from src.services.workflow_attempt_guard_service import capture_current_sheet_input, capture_selected_pdf_receipt
    from src.services.canonical_ocr_artifact_service import validate_payload
    from src.services.recognition_acceptance_service import payload_for_evidence

    with _projection_lock:
        receipt = next((proof for key, (_, proof) in _projections.items()
                        if key.hex() == token), None)
    if not receipt:
        shared = _shared_projection(order_id, token)
        if shared:
            receipt = shared[1]
    if receipt:
        return _versioned_match(order_id, receipt)

    with session_scope() as session:
        inputs = capture_current_sheet_input(order_id, read_session=session)
        if not inputs.get("evidence") or not inputs.get("configured_input") or inputs.get("draft"):
            return False
        order, error = _get_order_or_error(session, order_id)
        if error:
            return False
        pdf = capture_selected_pdf_receipt(session, order)
        key = _projection_key(order_id, inputs, pdf, False)
        if not key or key.hex() != token:
            return False
    validate_payload(payload_for_evidence(inputs["evidence"], copy_payload=False))
    with session_scope() as session:
        current = capture_current_sheet_input(order_id, read_session=session)
        return (current.get("workflow_revision") == inputs["workflow_revision"]
                and _projection_key(order_id, current, pdf, False) == key
                and verify_selected_pdf_receipt(session, pdf, read_only=True))


def _remember_projection(key, value, receipt=None):
    if key is None:
        return
    snapshot = copy.deepcopy(value)
    with _projection_lock:
        _projections[key] = (snapshot, receipt)
        _projections.move_to_end(key)
        if len(_projections) > 4:
            _projections.popitem(last=False)


def _read_projection(key):
    with _projection_lock:
        value = _projections.get(key)
    return copy.deepcopy(value[0]) if value else None


def _recheck_projection(order_id, key, result, original, pdf_receipt, include_legacy):
    """Match both independent snapshots, including evidence, and verify live files."""
    from src.services.canonical_ocr_artifact_service import validate_payload
    from src.services.recognition_acceptance_service import payload_for_evidence
    from src.services.workflow_attempt_guard_service import capture_current_sheet_input

    validate_payload(payload_for_evidence(original["evidence"], copy_payload=False))
    with session_scope() as session:
        current = capture_current_sheet_input(order_id, read_session=session)
        # Never span a concurrent review, even if it preserves the projection.
        if (current.get("workflow_revision") != original["workflow_revision"]
                or _projection_key(order_id, current, pdf_receipt, include_legacy) != key):
            return None, "current_sheet_input_changed"
        if not verify_selected_pdf_receipt(session, pdf_receipt, read_only=True):
            return None, "selected_pdf_input_mismatch"
    return result, None


def prepare_shared_sheet(order_id: str):
    """Publish only on explicit preparation. GET stays strictly read-only."""
    from src.services import computation_cache as cache
    result, error = build_sheet_from_selected_ocr(order_id)
    if error or not result or not result.get("projection_token"):
        return result, error
    key = bytes.fromhex(result["projection_token"])
    with _projection_lock:
        entry = _projections.get(key)
    if entry and entry[1]:
        value, (digest, packet) = entry
        with session_scope() as derived:
            if cache.available(derived):
                target = cache.identity("sheet/v2", order_id, digest.hex())
                if cache.read(derived, target) is None:
                    cache.publish(derived, target, cache.encode([value, packet]))
    return result, None


def build_sheet_from_selected_ocr(order_id: str, *, include_legacy_quantity_basis: bool = False) -> tuple[dict[str, Any] | None, str | None]:
    return build_sheet_from_ocr_evidence(order_id, include_legacy_quantity_basis=include_legacy_quantity_basis)



def build_sheet_from_ocr_evidence(
    order_id: str, *, evidence_run_override: dict[str, Any] | None = None,
    synchronous_write_input: dict[str, Any] | None = None,
    include_legacy_quantity_basis: bool = False,
) -> tuple[dict[str, Any] | None, str | None]:
    """Project a stored selected/candidate result without selecting or persisting it."""
    try:
        return _build_sheet_from_selected_ocr(
            order_id, evidence_run_override=evidence_run_override,
            synchronous_write_input=synchronous_write_input,
            include_legacy_quantity_basis=include_legacy_quantity_basis,
        )
    except (ValueError, CanonicalStoreError) as exc:
        return None, str(exc)



def _build_sheet_from_selected_ocr(
    order_id: str, *, evidence_run_override: dict[str, Any] | None = None,
    synchronous_write_input: dict[str, Any] | None = None,
    include_legacy_quantity_basis: bool = False,
) -> tuple[dict[str, Any] | None, str | None]:
    from src.services.initial_saved_import_service import get_binding
    from src.services.initial_saved_source_service import current_sheet_payload
    from src.services.projection_versions import source_versions
    versions = compact = None
    if evidence_run_override is None and synchronous_write_input is None and not include_legacy_quantity_basis:
        with _projection_lock:
            previous = next(((value, proof) for value, proof in reversed(_projections.values())
                             if proof and value["order_id"] == order_id), None)
        if not previous:
            previous = _shared_projection(order_id)
        if previous and _versioned_match(order_id, previous[1]):
            return copy.deepcopy(previous[0]), None
    with session_scope() as session:
        imported = get_binding(session, order_id)
        if imported is not None:
            snapshot = imported["snapshot"]
            if snapshot["evidence"] is None:
                return None, "selected_ocr_required"
            if evidence_run_override is not None and evidence_run_override.get("id") != snapshot["evidence"]["id"]:
                return None, "initial_saved_import_candidate_not_selected"
            return {"order_id": order_id, "selected_ocr_result_id": snapshot["evidence"]["id"],
                    "sheet": current_sheet_payload(snapshot), "source": "initial_saved_import/v1"}, None
        if evidence_run_override is None and synchronous_write_input is None and not include_legacy_quantity_basis:
            from src.services.workflow_attempt_guard_service import projection_dependencies
            versions = source_versions(session, order_id)
            if versions:
                compact = projection_dependencies(session, order_id)
                if compact and compact["evidence"] != versions["order_ocr_evidence_runs"]:
                    return None, "current_sheet_input_changed"
                if compact:
                    row = session.get(OrderOcrEvidenceRun, compact["evidence"]["id"])
                    if (row is None or row.order_id != order_id
                            or not (row.payload_json or {}).get("hakodate_canonical_pipeline")):
                        compact = None
                    else:
                        # The read owns a detached reference. Recheck the version
                        # before publication, including changes to the selected row.
                        session.expunge(row)
                        selected_row = row
                        selected_fields = {c.key: getattr(row, c.key) for c in row.__table__.columns
                                           if c.computed is None}
    from src.services.workflow_attempt_guard_service import (
        capture_current_sheet_input, bind_current_sheet_input, validate_current_sheet_input, snapshots_equal,
        capture_selected_pdf_receipt,
    )
    publication_input = compact or capture_current_sheet_input(order_id)
    key = None
    selected = selected_fields if compact else publication_input.get("evidence") or {}
    if (evidence_run_override is None and synchronous_write_input is None
            and not publication_input.get("draft") and publication_input.get("configured_input")
            and not (publication_input.get("workflow") or {}).get("draft_id")
            and selected.get("id") and isinstance(selected.get("payload_json"), dict)
            and selected["payload_json"].get("hakodate_canonical_pipeline")):
        with session_scope() as session:
            order, error = _get_order_or_error(session, order_id)
            if error:
                return None, error
            initial_pdf = capture_selected_pdf_receipt(session, order)
        key = _projection_key(order_id, publication_input, initial_pdf, include_legacy_quantity_basis)
        cached = None if compact else _read_projection(key)
        if cached is not None:
            return _recheck_projection(order_id, key, cached, publication_input, initial_pdf, include_legacy_quantity_basis)
    with session_scope() as session:
        order, error = _get_order_or_error(session, order_id)
        if error:
            return None, error
        workflow = _get_workflow_readonly(session, order.id)
        if workflow is None:
            return None, "workflow_not_initialized"
        if not workflow.evidence_run_id:
            return None, "selected_ocr_required"
        evidence_id = (
            _normalize_id(evidence_run_override.get("id"))
            if isinstance(evidence_run_override, dict) else workflow.evidence_run_id
        )
        if compact and (evidence_id != selected["id"] or source_versions(session, order_id) != versions):
            return None, "current_sheet_input_changed"
        evidence = selected_row if compact else session.get(OrderOcrEvidenceRun, evidence_id) if evidence_id else None
        if evidence is None or evidence.order_id != order.id:
            return None, "selected_ocr_missing"
        from src.services.canonical_ocr_artifact_service import _EvidenceAnalysis
        analysis = _EvidenceAnalysis()
        evidence_snapshot = selected if compact else copy.deepcopy({column.key: getattr(evidence, column.key) for column in evidence.__table__.columns if column.computed is None})
        from src.services.recognition_acceptance_service import payload_for_evidence
        payload = payload_for_evidence(evidence, copy_payload=compact is None)
        meta = _workflow_meta(workflow)
        context_error = _workflow_v2_projection_context_error(meta)
        if context_error:
            return None, context_error
        workflow_template_version_id, template_error = _require_existing_workflow_template_version(
            session,
            order=order,
            workflow=workflow,
            meta=meta,
        )
        if template_error:
            return None, template_error
        template_version_id, template_error = _resolve_evidence_template_version(
            evidence,
            workflow,
            meta,
            required_template_version_id=workflow_template_version_id,
        )
        if template_error:
            return None, template_error
        facility_id = _normalize_id(meta.get("facility_id"))
        template_id = _normalize_id(meta.get("template_id"))
        selected_ocr_result_id = evidence.id
        order_service_module = _get_order_service_module()
        if key is not None:
            # The selected read already owns a complete, detached input snapshot.
            # A candidate or write still needs the separate compare-and-swap proof.
            if (workflow.revision != publication_input["workflow_revision"]
                    or (not compact and not snapshots_equal(selected, evidence_snapshot))
                    or workflow.template_version_id != evidence.template_version_id):
                return None, "current_sheet_input_changed"
            serialized = selected
            captured = {"input_versions": {"order": publication_input["order"]},
                        "configured_input": publication_input["configured_input"],
                        "physical_menu_entries": publication_input["physical_menu_entries"],
                        "selected_pdf_receipt": initial_pdf}
        else:
            captured = order_service_module._capture_synchronous_cache_write_input(order.id, write_session=session, _analysis=analysis)
            if not isinstance(captured, dict) or captured.get("evidence_run_id") != workflow.evidence_run_id:
                return None, "synchronous_input_missing"
            if synchronous_write_input is not None and any(
                not snapshots_equal(value, synchronous_write_input.get(key)) for key, value in captured.items()
            ):
                return None, "synchronous_input_conflict"
            if evidence_run_override is not None:
                serialized = ocr_evidence_service._serialize_evidence_run(evidence, include_payload=True, _analysis=analysis)
                if not snapshots_equal(evidence_run_override, serialized):
                    return None, "candidate_evidence_changed"
            else:
                serialized = captured["evidence"]
        rejection = ocr_evidence_service.evidence_run_selectability_error(evidence, _analysis=analysis)
        if rejection:
            return None, rejection
        pdf_receipt = captured["selected_pdf_receipt"]
        assignment = None
        if key and versions and versions["order_ocr_evidence_runs"]["id"] == evidence.id:
            from src.services import computation_cache as cache
            from src.services.projection_versions import assignment_key, read_assignment
            if cache.available(session):
                identity = assignment_key(order_id, versions["order_ocr_evidence_runs"],
                                          facility_id, template_id, captured["configured_input"]["facility"])
                assignment = read_assignment(session, identity)
    if not isinstance(payload, dict):
        return None, "selected_ocr_payload_missing"
    if not facility_id:
        return None, "facility_id_required"

    try:
        order_service_module._validate_selected_hakodate_artifacts(serialized, captured, _analysis=analysis)
    except ValueError as exc:
        return None, str(exc)
    result, error = _project_selected_sheet(
        order_service_module, order_id, facility_id, template_id, payload, captured,
        meta, selected_ocr_result_id, template_version_id, include_legacy_quantity_basis,
        **({"assignment": assignment} if assignment is not None else {}),
    )
    if error:
        return None, error
    if key and versions:
        receipt = ((key, _artifact_packet(order_id, selected)) if compact else
                   _versioned_receipt(order_id, publication_input, versions, initial_pdf, include_legacy_quantity_basis))
        if receipt:
            if not _versioned_match(order_id, receipt, expected_revision=publication_input["workflow_revision"]):
                return None, "current_sheet_input_changed"
            result = {**result, "projection_token": key.hex()}
            _remember_projection(key, result, receipt)
            return result, None
    projected = result["sheet"]
    # A candidate is not part of the selected-input receipt: re-read it as well.
    with session_scope() as session:
        validate_current_sheet_input(session, order_id, bind_current_sheet_input(
            {"order_id": order_id, "sheet": projected}, publication_input,
        ))
        current = session.get(OrderOcrEvidenceRun, selected_ocr_result_id, populate_existing=True)
        if current is None or not snapshots_equal(
            evidence_snapshot, {column.key: getattr(current, column.key) for column in current.__table__.columns if column.computed is None},
        ):
            return None, "candidate_evidence_changed"
        if not verify_selected_pdf_receipt(session, pdf_receipt, read_only=True):
            return None, "selected_pdf_input_mismatch"
        order_service_module._validate_selected_hakodate_artifacts(serialized, captured)
    if key is not None:
        result = {**result, "projection_token": key.hex()}
    _remember_projection(key, result)
    return result, None


def _project_selected_sheet(order_service_module, order_id, facility_id, template_id, payload, captured,
                            meta, selected_ocr_result_id, template_version_id, include_legacy_quantity_basis,
                            *, assignment=None):
    assignment = assignment or order_service_module._build_hakodate_evidence_assignment_from_payload(  # noqa: SLF001
        order_id=order_id,
        facility_id=facility_id,
        template_id=template_id or None,
        payload=payload,
        facility_config=captured["configured_input"]["facility"],
    )
    if not isinstance(assignment, dict):
        return None, "assignment_unavailable"
    base_sheet, sheet_error = order_service_module._build_hakodate_weekly_menu_base_sheet(order_id, synchronous_write_input=captured)  # noqa: SLF001
    if sheet_error:
        return None, sheet_error
    if not isinstance(base_sheet, dict):
        return None, "sheet_unavailable"
    target_cells = list(assignment.get("target_cells") or [])
    base_sheet = _align_hakodate_sheet_payload_for_workflow(
        order_service_module,
        base_sheet,
        target_cells,
    )
    projected = order_service_module._apply_hakodate_sheet_output_to_sheet_payload(  # noqa: SLF001
        base_sheet=base_sheet,
        assignment=assignment,
        facility_config=_facility_config_with_expanded_cell_mode(
            captured["configured_input"]["facility"],
            meta.get("expanded_cell_copy_mode"),
        ),
        week_sheet_name=None,
        project_editable_quantities=False,
    )
    projected["source"] = "workflow_v2_selected_ocr_projection"
    projected["base_evidence_run_id"] = selected_ocr_result_id
    projected["template_version_id"] = template_version_id or None
    projected["selected_ocr_result_id"] = selected_ocr_result_id
    projected["template_id"] = template_id or projected.get("template_id")
    projected["expanded_cell_copy_mode"] = _normalize_expanded_cell_copy_mode(meta.get("expanded_cell_copy_mode"))
    target_cell_map = _compact_target_cell_map_for_sheet(
        target_cells=target_cells,
        fields=[str(field or "").strip() for field in (projected.get("fields") or [])],
        row_count=len(projected.get("rows") or []),
    )
    projected["target_cell_map"] = target_cell_map
    from src.services.sheet_quantity_value_service import editable_sheet
    legacy_quantity_basis = projected
    projected = editable_sheet(projected)
    result = {
        "order_id": order_id,
        "selected_ocr_result_id": selected_ocr_result_id,
        "sheet": projected,
        "target_cell_map": target_cell_map,
        "assignment_summary": assignment.get("metrics") if isinstance(assignment.get("metrics"), dict) else {},
        "blockers": list(projected.get("blockers") or []),
        "warnings": list(projected.get("warnings") or []),
        "source": "workflow_v2_selected_ocr_projection",
        **({"legacy_quantity_basis": legacy_quantity_basis} if include_legacy_quantity_basis else {}),
    }
    return result, None


@workflow_command
def run_sheet_anomaly_review(
    order_id: str,
    *,
    sheet: dict[str, Any] | None = None,
    model: str | None = None,
    use_llm: bool | None = None,
) -> tuple[dict[str, Any] | None, str | None]:
    with session_scope() as session:
        order, error = _get_order_or_error(session, order_id)
        if error:
            return None, error
        workflow = _get_or_create_workflow(session, order.id)
        template_error = _selected_workflow_template_error(session, order, workflow)
        if template_error:
            return None, template_error
        review_sheet = sheet if isinstance(sheet, dict) else None
        if review_sheet is None and not workflow.draft_id:
            return None, "saved_sheet_required"
        draft = session.get(OrderSheetDraft, workflow.draft_id) if workflow.draft_id else None
        source_saved_sheet_id = None
        if review_sheet is None:
            if draft is None or draft.order_id != order.id:
                return None, "saved_sheet_missing"
            workflow_template_version_id, template_error = _require_existing_workflow_template_version(
                session, order=order, workflow=workflow, meta=_workflow_meta(workflow),
            )
            if template_error:
                return None, template_error
            draft_template_version_id = _normalize_id(draft.template_version_id)
            if workflow_template_version_id and draft_template_version_id != workflow_template_version_id:
                return None, "saved_sheet_template_mismatch"
            review_sheet = draft.draft_sheet_json if isinstance(draft.draft_sheet_json, dict) else {}
            source_saved_sheet_id = draft.id
        from src.services.sheet_quantity_value_service import editable_sheet
        review_sheet = editable_sheet(review_sheet)
        anomaly_review = workflow_v2_sheet_review_service.build_sheet_anomaly_report(
            sheet=review_sheet,
            evidence_payload=None,
            model=model,
            use_llm=use_llm,
        )
        sheet_hash = _stable_json_hash(review_sheet)
        anomaly_review_id = _new_id("OAR")
        anomaly_review["anomaly_review_id"] = anomaly_review_id
        anomaly_review["source_saved_sheet_id"] = source_saved_sheet_id
        anomaly_review["source"] = "unsaved_sheet" if sheet is not None else "saved_sheet"
        anomaly_review["source_bagging_result_id"] = None
        anomaly_review["sheet_hash"] = sheet_hash
        anomaly_review['quantity_value_version'] = 1
        meta = _workflow_meta(workflow)
        if sheet is None:
            meta["anomaly_review_id"] = anomaly_review_id
            meta["anomaly_review"] = anomaly_review
        else:
            meta["anomaly_review_id"] = anomaly_review_id
            meta["anomaly_review"] = anomaly_review
        _set_pre_save_check(
            meta,
            "anomaly_review",
            sheet_hash=sheet_hash,
            payload={"anomaly_review_id": anomaly_review_id},
        )
        _write_workflow_meta(workflow, meta)
        revision_error = _finalize_workflow_mutation(session, workflow)
        if revision_error:
            return {"workflow": _serialize_workflow(workflow)}, revision_error
        return {
            "workflow": _serialize_workflow(workflow),
            "anomaly_review": anomaly_review,
            "pre_save_checks": _workflow_pre_save_checks(meta),
            "pre_save_status": _pre_save_status_for_sheet(meta, sheet_hash),
        }, None



@workflow_command
def dismiss_sheet_anomaly_warning(
    *,
    order_id: str,
    sheet: dict[str, Any],
    warning: dict[str, Any],
) -> tuple[dict[str, Any] | None, str | None]:
    if not isinstance(sheet, dict):
        return None, "sheet_required"
    if not isinstance(warning, dict):
        return None, "anomaly_warning_required"
    from src.services.sheet_quantity_value_service import editable_sheet
    sheet = editable_sheet(sheet)
    sheet_hash = _stable_json_hash(sheet)
    with session_scope() as session:
        order, error = _get_order_or_error(session, order_id)
        if error:
            return None, error
        workflow = _get_or_create_workflow(session, order.id)
        if not workflow.evidence_run_id:
            return None, "selected_ocr_required"
        meta = _workflow_meta(workflow)
        anomaly_review = meta.get("anomaly_review")
        if not isinstance(anomaly_review, dict):
            return None, "anomaly_review_required"
        review_hash = _normalize_id(anomaly_review.get("sheet_hash"))
        warnings = anomaly_review.get("warnings")
        if not isinstance(warnings, list):
            return None, "anomaly_review_warnings_missing"
        next_warnings, removed = _remove_first_matching_sheet_anomaly_warning(warnings, warning)
        if not removed:
            return None, "anomaly_warning_not_found"
        dismissed = anomaly_review.get("dismissed_warnings")
        dismissed_warnings = [item for item in dismissed if isinstance(item, dict)] if isinstance(dismissed, list) else []
        next_review = dict(anomaly_review)
        next_review["warnings"] = next_warnings
        next_review["dismissed_warnings"] = dismissed_warnings + [
            {
                "warning": dict(warning),
                "dismissed_at": _now().isoformat(),
            }
        ]
        next_review["summary"] = {
            **(next_review.get("summary") if isinstance(next_review.get("summary"), dict) else {}),
            "warning_count": len(next_warnings),
            "dismissed_warning_count": len(next_review["dismissed_warnings"]),
        }
        next_review["sheet_hash"] = review_hash or sheet_hash
        anomaly_review_id = _normalize_id(next_review.get("anomaly_review_id")) or _new_id("OAR")
        next_review["anomaly_review_id"] = anomaly_review_id
        meta["anomaly_review_id"] = anomaly_review_id
        meta["anomaly_review"] = next_review
        _set_pre_save_check(
            meta,
            "anomaly_review",
            sheet_hash=sheet_hash,
            payload={"anomaly_review_id": anomaly_review_id},
        )
        _write_workflow_meta(workflow, meta)
        revision_error = _finalize_workflow_mutation(session, workflow)
        if revision_error:
            return {"workflow": _serialize_workflow(workflow)}, revision_error
        return {
            "workflow": _serialize_workflow(workflow),
            "anomaly_review": next_review,
            "pre_save_checks": _workflow_pre_save_checks(meta),
            "pre_save_status": _pre_save_status_for_sheet(meta, sheet_hash),
        }, None
