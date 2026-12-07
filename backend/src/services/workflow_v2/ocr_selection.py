"""Ocr selection implementation for order_workflow_v2_service."""
from __future__ import annotations
from .commands import Any

from . import commands as state
from .commands import (
    AuditLog,
    OcrJob,
    OrderBaggingResult,
    OrderConfirmedSnapshot,
    OrderCurrentState,
    OrderOcrEvidenceRun,
    OrderOutputBundle,
    OrderSheetDraft,
    OrderSheetPatchCandidate,
    _WORKFLOW_STATE_UI,
    capture_reparse_read_input,
    capture_selected_pdf_receipt,
    copy,
    facility_template_version_service,
    ocr_evidence_service,
    or_,
    order_output_artifact_service,
    read_history,
    retain_read_models,
    session_scope,
    uuid4,
    verify_selected_pdf_receipt,
)
from .commands import (
    _canonical_workflow_v2_state,
    _clear_pre_save_checks,
    _clear_step4_meta_references,
    _effective_workflow_template_version_id,
    _evidence_selection_blocker,
    _finalize_workflow_mutation,
    _get_or_create_workflow,
    _get_order_or_error,
    _get_order_service_module,
    _get_workflow_readonly,
    _inspection_call,
    _normalize_expanded_cell_copy_mode,
    _normalize_id,
    _now,
    _require_existing_workflow_template_version,
    _resolve_evidence_template_version,
    _selected_workflow_template_error,
    _serialize_datetime,
    _serialize_workflow,
    _serialize_workflow_checked,
    _workflow_menu_amount_resolution,
    _workflow_meta,
    _workflow_meta_has_confirmed_context,
    _workflow_revision,
    _write_workflow_meta,
    workflow_command,
)
from .projection import (
    _finalize_workflow_blocker,
    _require_workflow_template_version_from_context,
    _workflow_has_downstream_lineage,
    _workflow_meta_has_resolved_template,
    _workflow_v2_projection_context_error,
)
from .context import (
    _clear_downstream_references_before_delete,
    _delete_materialized_downstream_rows_for_order,
)


def _serialize_ocr_result(row: OrderOcrEvidenceRun, *, selected: bool, _analysis=None, include_execution_details: bool = True, _read_operation=None) -> dict[str, Any]:
    from src.services.recognition_acceptance_service import KEY
    payload = row.payload_json if isinstance(row.payload_json, dict) else {}
    manifest = row.artifact_manifest_json if isinstance(row.artifact_manifest_json, dict) else {}
    hakodate_overlay = payload.get("hakodate_overlay") if isinstance(payload.get("hakodate_overlay"), dict) else {}
    overlay_uri = _normalize_id(hakodate_overlay.get("uri") or hakodate_overlay.get("overlay_uri"))
    overlay_url = _normalize_id(hakodate_overlay.get("url") or hakodate_overlay.get("overlay_url"))
    sheet_review_base_uri = _normalize_id(hakodate_overlay.get("sheet_review_base_uri"))
    sheet_review_base_url = _normalize_id(hakodate_overlay.get("sheet_review_base_url"))
    if overlay_uri and not overlay_url:
        signed_url = _inspection_call("sign_url", getattr(_get_order_service_module(), "_signed_url_from_uri", lambda _uri: None), overlay_uri)
        overlay_url = _normalize_id(signed_url)
    if sheet_review_base_uri and not sheet_review_base_url:
        signed_url = _inspection_call("sign_url", getattr(_get_order_service_module(), "_signed_url_from_uri", lambda _uri: None), sheet_review_base_uri)
        sheet_review_base_url = _normalize_id(signed_url)
    overlay_status = "ready" if overlay_url else "missing"
    selectable = _inspection_call("selectability", ocr_evidence_service.evidence_run_is_selectable, row,
                                  _analysis=_analysis, _read_operation=_read_operation)
    execution = payload.get("_ocr_execution")
    if not include_execution_details and isinstance(execution, dict):
        execution = {key: execution[key] for key in (
            "order_id", "evidence_run_id", "job_id", "workflow_attempt_id", "workflow_revision",
            "execution_id", "nonworkflow_execution_id", "disposition", "producer_version",
        ) if key in execution}
    return {
        "ocr_result_id": row.id,
        "order_id": row.order_id,
        "template_version_id": row.template_version_id,
        "schema_version": row.schema_version,
        "producer_version": row.producer_version,
        "source": row.source,
        "status": row.status,
        "selected": selected,
        "execution_lineage": copy.deepcopy(execution),
        **({"execution_details_state": "not_loaded"} if not include_execution_details else {}),
        "result_disposition": payload["_ocr_execution"].get("disposition") if isinstance(payload.get("_ocr_execution"), dict) else None,
        "selectable": selectable,
        "recognition_review": copy.deepcopy(payload.get("hakodate_recognition_review")),
        "recognition_acceptance": copy.deepcopy(manifest.get(KEY)) if selectable else None,
        "artifact_manifest": manifest,
        "artifact_digest": row.artifact_digest,
        "pipeline_version": payload.get("pipeline_version") or row.producer_version,
        "overlay_url": overlay_url or None,
        "overlay_uri": overlay_uri or None,
        "sheet_review_base_url": sheet_review_base_url or None,
        "sheet_review_base_uri": sheet_review_base_uri or None,
        "overlay_status": overlay_status,
        "overlay_message": None if overlay_url else "このOCR結果には表示可能なoverlay成果物がありません。",
        "created_at": _serialize_datetime(row.created_at),
    }



def _compact_target_cell_map_for_sheet(
    *,
    target_cells: list[Any],
    fields: list[str],
    row_count: int,
) -> list[dict[str, Any]]:
    field_index = {str(field or "").strip(): idx for idx, field in enumerate(fields) if str(field or "").strip()}
    compact: list[dict[str, Any]] = []
    def _sheet_field(value: object) -> str:
        token = str(value or "").strip()
        return "remarks" if token == "note" else token

    for target in target_cells:
        if not isinstance(target, dict):
            continue
        metadata = target.get("metadata") if isinstance(target.get("metadata"), dict) else {}
        truth = metadata.get("truth") if isinstance(metadata.get("truth"), dict) else {}
        field = ""
        logical_targets = target.get("logical_targets") if isinstance(target.get("logical_targets"), list) else []
        candidates = [
            target.get("semantic_field"),
            target.get("field"),
            *[
                candidate
                for logical_target in logical_targets
                if isinstance(logical_target, dict)
                for candidate in (logical_target.get("semantic_field"), logical_target.get("field"))
            ],
            truth.get("field"),
        ]
        for candidate in candidates:
            candidate_field = _sheet_field(candidate)
            if candidate_field and candidate_field in field_index:
                field = candidate_field
                break
        col_index = field_index.get(field)
        try:
            row_index = int(truth.get("row_index"))
        except (TypeError, ValueError):
            row_index = -1
        bbox = target.get("bbox") if isinstance(target.get("bbox"), list) else None
        center = target.get("center") if isinstance(target.get("center"), list) else None
        if row_index < 0 or row_index >= row_count or col_index is None or not bbox or len(bbox) != 4:
            continue
        compact.append(
            {
                "target_row_index": row_index,
                "target_col_index": col_index,
                "field": field,
                "sheet_cell": target.get("sheet_cell") or target.get("target_cell_id"),
                "target_cell_id": target.get("target_cell_id"),
                "bbox": [float(value) for value in bbox],
                "center": [float(value) for value in center[:2]] if center and len(center) >= 2 else None,
            }
        )
    return compact



def _align_hakodate_sheet_payload_for_workflow(
    order_service_module: Any,
    sheet: dict[str, Any],
    target_cells: list[Any],
) -> dict[str, Any]:
    aligner = getattr(order_service_module, "_align_hakodate_sheet_payload_to_target_cells", None)
    if not callable(aligner):
        return sheet
    aligned = aligner(sheet, target_cells)
    return aligned if isinstance(aligned, dict) else sheet



def list_ocr_results(order_id: str) -> tuple[dict[str, Any] | None, str | None]:
    with session_scope() as session, session.no_autoflush, retain_read_models(session), \
            ocr_evidence_service._EvidenceReadOperation(session) as read_operation:
        order, error = _get_order_or_error(session, order_id)
        if error:
            return None, error
        workflow = _get_workflow_readonly(session, order.id)
        return _project_ocr_candidates(session, order=order, workflow=workflow, _read_operation=read_operation)



def _project_ocr_candidates(session, *, order, workflow, rows=None, serialized_rows=None, _analysis=None, checked_workflow=None, _read_operation=None):
    from src.services.canonical_ocr_artifact_service import _EvidenceAnalysis
    if _analysis is None:
        _analysis = _EvidenceAnalysis()
    workflow_meta = _workflow_meta(workflow) if workflow is not None else {}
    workflow_template_version_id = (
        _effective_workflow_template_version_id(workflow, workflow_meta)
        if workflow is not None
        else None
    )
    if workflow is not None and workflow_template_version_id:
        workflow_template_version_id, _template_error = _require_existing_workflow_template_version(
            session, order=order, workflow=workflow, meta=workflow_meta,
        )
    if rows is None:
        rows = read_history(session, order.id)
    visible_rows = rows
    hidden_template_mismatch_result_count = 0
    if workflow is not None:
        visible_rows = []
        for row in rows:
            row_template_version_id = _normalize_id(row.template_version_id)
            if workflow_template_version_id and row_template_version_id == workflow_template_version_id:
                visible_rows.append(row)
            else:
                hidden_template_mismatch_result_count += 1
    selected_ocr_result_id = workflow.evidence_run_id if workflow is not None else None
    if serialized_rows is None:
        from src.services.recognition_acceptance_service import KEY
        canonical_rows = []
        for row in visible_rows:
            if ((row.id == selected_ocr_result_id or KEY in (row.artifact_manifest_json or {}))
                    and not isinstance(row, OrderOcrEvidenceRun)):
                canonical = session.get(OrderOcrEvidenceRun, row.id)
                if canonical is None or canonical.order_id != order.id:
                    return None, "ocr_result_not_found"
                row = canonical
            canonical_rows.append(row)
        visible_rows = canonical_rows
    if checked_workflow is None and workflow is not None:
        checked_workflow = _serialize_workflow_checked(
            session, order=order, workflow=workflow, _analysis=_analysis,
            _read_operation=_read_operation,
            _read_context=(order, workflow) if _read_operation is not None else None,
        )
    return {
        "order_id": order.id,
        "selected_ocr_result_id": selected_ocr_result_id,
        "workflow_state": checked_workflow["state"] if checked_workflow is not None else "not_initialized",
        "blockers": checked_workflow["blockers"] if checked_workflow is not None else ["workflow_not_initialized"],
        "candidate_template_version_id": workflow_template_version_id,
        "hidden_template_mismatch_result_count": hidden_template_mismatch_result_count,
        "results": [
            serialized_rows[row.id] if serialized_rows is not None else _serialize_ocr_result(
                row, selected=row.id == selected_ocr_result_id,
                _analysis=_analysis if row.id == selected_ocr_result_id else _EvidenceAnalysis(),
                _read_operation=_read_operation if row.id == selected_ocr_result_id else None,
            )
            for row in visible_rows
        ],
    }, None



def get_ocr_result(order_id: str, ocr_result_id: str) -> tuple[dict[str, Any] | None, str | None]:
    """Return one current-template OCR candidate with its exact persisted payload."""
    normalized_result_id = _normalize_id(ocr_result_id)
    if not normalized_result_id:
        return None, "ocr_result_not_found"
    with session_scope() as session, session.no_autoflush:
        order, error = _get_order_or_error(session, order_id)
        if error:
            return None, error
        workflow = _get_workflow_readonly(session, order.id)
        if workflow is None:
            return None, "workflow_not_initialized"
        workflow_meta = _workflow_meta(workflow)
        workflow_template_version_id = _effective_workflow_template_version_id(workflow, workflow_meta)
        if not workflow_template_version_id:
            return None, "template_unresolved"
        workflow_template_version_id, template_error = _require_existing_workflow_template_version(
            session, order=order, workflow=workflow, meta=workflow_meta,
        )
        if template_error:
            return None, template_error
        row = (
            session.query(OrderOcrEvidenceRun)
            .filter(
                OrderOcrEvidenceRun.id == normalized_result_id,
                OrderOcrEvidenceRun.order_id == order.id,
                OrderOcrEvidenceRun.template_version_id == workflow_template_version_id,
            )
            .one_or_none()
        )
        if row is None:
            return None, "ocr_result_not_found"
        return ocr_evidence_service._serialize_evidence_run(row, include_payload=True), None



def _delete_downstream_after_ocr_change(session: Any, order_id: str, *, preserve_saved: bool = False) -> None:
    _delete_materialized_downstream_rows_for_order(session, order_id)
    _clear_downstream_references_before_delete(session, order_id, clear_evidence=True)
    session.query(OrderConfirmedSnapshot).filter(OrderConfirmedSnapshot.order_id == order_id).delete(synchronize_session=False)
    order_output_artifact_service.delete_artifacts_for_order(session, order_id)
    session.flush()
    if not preserve_saved:
        session.query(OrderSheetDraft).filter(OrderSheetDraft.order_id == order_id).delete(synchronize_session=False)



@workflow_command
def set_expanded_cell_copy_mode(order_id: str, mode: str) -> tuple[dict[str, Any] | None, str | None]:
    normalized_mode = _normalize_expanded_cell_copy_mode(mode)
    if normalized_mode != str(mode or "").strip().lower():
        return None, "expanded_cell_copy_mode_invalid"

    with session_scope() as session:
        order, error = _get_order_or_error(session, order_id)
        if error:
            return None, error
        workflow = _get_or_create_workflow(session, order.id)
        meta = _workflow_meta(workflow)
        template_error = _selected_workflow_template_error(session, order, workflow)
        if template_error:
            return None, template_error
        previous_mode = _normalize_expanded_cell_copy_mode(meta.get("expanded_cell_copy_mode"))
        if previous_mode == normalized_mode:
            error = _finalize_workflow_mutation(session, workflow, unchanged=True)
            return _serialize_workflow(workflow), error
        prior_proof = meta.get("bagging_input_proof")
        if not isinstance(prior_proof, dict) or prior_proof.get("bagging_result_id") != meta.get("bagging_result_id"):
            prior_proof = None
        meta["expanded_cell_copy_mode"] = normalized_mode
        # Retire current output acceptance, not the operator's canonical input or
        # immutable output history. Readers require these exact current refs/proof.
        _clear_step4_meta_references(meta)
        meta.pop("bagging_input_proof", None)
        workflow.confirmed_snapshot_id = None
        if _normalize_id(order.status) == "確定":
            order.status = "要確認"
        if workflow.draft_id:
            workflow.state = "sheet_saved"
            workflow.headline = "拡大セル設定を変更しました。保存済みシートを保持しています。出力を再確認してください"
            workflow.primary_action = "run_bagging"
        elif workflow.evidence_run_id:
            workflow.state = "ocr_selected"
            workflow.headline = "拡大セル設定を変更しました。選択OCRからシートを作成できます"
            workflow.primary_action = "edit_sheet"
        elif _workflow_meta_has_confirmed_context(meta) and _workflow_meta_has_resolved_template(meta):
            workflow.state = "context_confirmed"
            workflow.headline = "拡大セル設定を変更しました。OCRを実行してください"
            workflow.primary_action = "run_ocr"
        else:
            workflow.state = "uploaded"
            workflow.headline = "PDFと施設・週次を確認してください"
            workflow.primary_action = "confirm_context"
        workflow.last_transition_at = _now()
        _write_workflow_meta(workflow, meta)
        revision_error = _finalize_workflow_mutation(session, workflow, retired_bagging_proof=prior_proof)
        if revision_error:
            return _serialize_workflow(workflow), revision_error
        return _serialize_workflow(workflow), None



@workflow_command
def select_ocr_result(
    order_id: str, ocr_result_id: str
) -> tuple[dict[str, Any] | None, str | None]:
    from src.services.canonical_ocr_artifact_service import _EvidenceAnalysis
    analysis = _EvidenceAnalysis()
    normalized_ocr_result_id = _normalize_id(ocr_result_id)
    if not normalized_ocr_result_id:
        return None, "ocr_result_id_required"

    with session_scope() as session:
        order, error = _get_order_or_error(session, order_id)
        if error:
            return None, error
        ocr_result = session.get(OrderOcrEvidenceRun, normalized_ocr_result_id)
        if ocr_result is None or ocr_result.order_id != order.id:
            return None, "ocr_result_not_found"
        selection_blocker = _evidence_selection_blocker(ocr_result, _analysis=analysis)
        if selection_blocker:
            workflow = _get_or_create_workflow(session, order.id)
            return _serialize_workflow(workflow), selection_blocker
        workflow = _get_or_create_workflow(session, order.id)
        context_error = _workflow_v2_projection_context_error(_workflow_meta(workflow))
        if context_error:
            return None, context_error
        meta = _workflow_meta(workflow)
        workflow_template_version_id, template_error = _require_workflow_template_version_from_context(
            session,
            order=order,
            workflow=workflow,
            meta=meta,
        )
        if template_error:
            revision_error = _finalize_workflow_blocker(session, workflow, template_error)
            return _serialize_workflow(workflow), revision_error or template_error
        evidence_template_version_id, template_error = _resolve_evidence_template_version(
            ocr_result,
            workflow,
            meta,
            required_template_version_id=workflow_template_version_id,
        )
        if template_error:
            # Refusing a candidate must not invalidate the current selection.
            return _serialize_workflow(workflow), template_error
        from src.services.recognition_acceptance_service import KEY
        if KEY in (ocr_result.artifact_manifest_json or {}):
            if (meta.get("latest_ocr_result_id") != ocr_result.id
                    or meta.get("ocr_job_id") != (ocr_result.payload_json or {}).get("_ocr_execution", {}).get("job_id")):
                return None, "recognition_review_result_changed"
            if workflow.draft_id and workflow.evidence_run_id != ocr_result.id:
                return None, "recognition_acceptance_saved_draft_conflict"
            try:
                captured = capture_reparse_read_input(session, order)
                captured["selected_pdf_receipt"] = capture_selected_pdf_receipt(session, order)
                if not verify_selected_pdf_receipt(session, captured["selected_pdf_receipt"]):
                    return None, "selected_pdf_input_mismatch"
                _get_order_service_module()._validate_selected_hakodate_artifacts(
                    ocr_evidence_service._serialize_evidence_run(ocr_result, include_payload=True, _analysis=analysis),
                    captured, _analysis=analysis)
            except ValueError as exc:
                return None, str(exc)
        selected_draft = None
        mismatched_saved_template = False
        if workflow.evidence_run_id == normalized_ocr_result_id and workflow.draft_id:
            draft = session.get(OrderSheetDraft, workflow.draft_id)
            if draft is None or draft.order_id != order.id or draft.base_evidence_run_id != ocr_result.id:
                return None, "saved_sheet_evidence_lineage_mismatch"
            if _normalize_id(draft.template_version_id) == workflow_template_version_id:
                selected_draft = draft
            else:
                mismatched_saved_template = True
        if selected_draft is not None:
            # Preserve valid operator edits, not a mismatched current selection.
            draft = selected_draft
            if workflow.state == "ocr_failed" and KEY in (ocr_result.artifact_manifest_json or {}):
                # Reconcile only the reviewed OCR failure, using existing lineage
                # and saved-sheet readiness. Unrelated blockers remain visible.
                previous_state = workflow.state
                workflow.state = "draft_ready"
                next_state = _canonical_workflow_v2_state(workflow, meta)
                workflow.state = previous_state
                next_headline, next_action = _WORKFLOW_STATE_UI.get(next_state, (workflow.headline, workflow.primary_action))
                review_blockers = {"evidence_unusable", "ocr_result_execution_lineage_mismatch", "hakodate_ocr_quantity_unresolved"}
                remaining = [item for item in (workflow.blockers_json or []) if item not in review_blockers]
                remaining.extend(item for item in (draft.blockers_json or []) if item not in remaining)
                remaining.extend(item for item in (draft.draft_sheet_json or {}).get("blockers", []) if item not in remaining)
                checked = _serialize_workflow_checked(session, order=order, workflow=workflow)
                remaining.extend(item for item in checked.get("blockers", []) if item not in review_blockers and item not in remaining)
                resolution = _workflow_menu_amount_resolution(session, order, workflow)
                if resolution.get("status") == "unresolved" and resolution.get("blocker") not in remaining:
                    remaining.append(resolution["blocker"])
                # Source capture may refresh this identity-map row. Publish the
                # transition only after all shared readiness reads have finished.
                workflow.state = next_state
                workflow.headline = next_headline
                workflow.primary_action = next_action
                workflow.blockers_json = remaining
                if remaining:
                    workflow.primary_action = "edit_sheet"
            workflow.last_transition_at = _now()
            revision_error = _finalize_workflow_mutation(session, workflow)
            return _serialize_workflow(workflow), revision_error
        if workflow.evidence_run_id != normalized_ocr_result_id or mismatched_saved_template:
            workflow.draft_id = None
            workflow.confirmed_snapshot_id = None
            session.flush()
            _delete_downstream_after_ocr_change(session, order.id, preserve_saved=True)
        workflow.template_version_id = evidence_template_version_id or workflow_template_version_id or None
        workflow.evidence_run_id = normalized_ocr_result_id
        workflow.draft_id = None
        workflow.confirmed_snapshot_id = None
        workflow.state = "ocr_selected"
        workflow.headline = "正解OCRが選択されました"
        workflow.primary_action = "edit_sheet"
        workflow.blockers_json = []
        workflow.warnings_json = []
        workflow.last_transition_at = _now()
        meta = _workflow_meta(workflow)
        meta["template_version_id"] = _normalize_id(workflow.template_version_id) or None
        meta["bagging_result_id"] = None
        meta["output_bundle_id"] = None
        _write_workflow_meta(workflow, meta)
        revision_error = _finalize_workflow_mutation(session, workflow)
        if revision_error:
            return _serialize_workflow(workflow), revision_error
        return _serialize_workflow(workflow), None



@workflow_command
def reset_ocr_selection(order_id: str, *, actor: str) -> tuple[dict[str, Any] | None, str | None]:
    """Retire current input/output references, preserving every immutable history row."""
    with session_scope() as session:
        order, error = _get_order_or_error(session, order_id)
        if error:
            return None, error
        workflow = _get_or_create_workflow(session, order.id)
        active = session.query(OcrJob.id).filter(
            OcrJob.order_id == order.id,
            or_(OcrJob.status.is_(None), OcrJob.status.notin_(
                ("done", "completed", "success", "failed", "error", "cancelled", "canceled", "stopped"))),
        ).first()
        if active or workflow.state == "ocr_running":
            return None, "ocr_reset_execution_active"
        meta = _workflow_meta(workflow)
        if (meta.get("ocr_reset") and not _workflow_has_downstream_lineage(workflow)
                and not meta.get("ocr_job_id")):
            return _serialize_workflow(workflow), None
        audit_id, reset_at = "AUD" + uuid4().hex, _now()
        current = session.get(OrderCurrentState, order.id)
        previous = {
            "revision": _workflow_revision(workflow), "state": workflow.state,
            "evidence_run_id": workflow.evidence_run_id, "draft_id": workflow.draft_id,
            "confirmed_snapshot_id": workflow.confirmed_snapshot_id,
            "ocr_job_id": meta.get("ocr_job_id"), "ocr_job_attempt_id": meta.get("ocr_job_attempt_id"),
            "latest_ocr_result_id": meta.get("latest_ocr_result_id"),
            "bagging_result_id": meta.get("bagging_result_id"), "output_bundle_id": meta.get("output_bundle_id"),
            "current_draft_id": current.draft_id if current else None,
            "current_evidence_run_id": current.evidence_run_id if current else None,
        }
        from src.services.workflow_attempt_guard_service import _json_snapshot
        previous['workflow'] = _json_snapshot({column.key:copy.deepcopy(getattr(workflow,column.key))
            for column in workflow.__table__.columns})
        previous['order_status'] = order.status
        session.add(AuditLog(id=audit_id, actor=actor, action="workflow_ocr_selection_reset",
            target=order.id, fac=order.facility_code, wek=order.week_code,
            metadata_json={"previous": previous, "history_preserved": True}, created_at=reset_at))
        for key in ("ocr_job_id", "ocr_job_attempt_id", "latest_ocr_result_id", "bagging_input_proof",
                    "pre_save_checks", "pre_save_status"):
            meta.pop(key, None)
        _clear_step4_meta_references(meta)
        meta["ocr_reset"] = {"audit_id": audit_id, "at": reset_at.isoformat(),
                             "retained_sheet_id": workflow.draft_id}
        workflow.evidence_run_id = None
        workflow.draft_id = None
        workflow.confirmed_snapshot_id = None
        workflow.state = "context_confirmed" if _workflow_meta_has_confirmed_context(meta) else "uploaded"
        workflow.headline = "履歴を保持してOCR選択を解除しました。OCRを再実行してください"
        workflow.primary_action = "run_ocr" if workflow.state == "context_confirmed" else "confirm_context"
        workflow.blockers_json = []
        workflow.warnings_json = []
        workflow.confidence_band = None
        workflow.last_transition_at = reset_at
        order.status = "要確認"
        if current is not None:
            # Preserve cached content too; its old revision receipt is no longer executable.
            current.draft_id = None
            current.evidence_run_id = None
        _write_workflow_meta(workflow, meta)
        revision_error = _finalize_workflow_mutation(session, workflow)
        return _serialize_workflow(workflow), revision_error



@workflow_command
def restore_ocr_selection(order_id: str, *, actor: str) -> tuple[dict[str, Any] | None, str | None]:
    """Restore audited retained references only while the reset still owns the current revision."""
    with session_scope() as session:
        order, error = _get_order_or_error(session, order_id)
        if error:
            return None, error
        workflow = _get_or_create_workflow(session, order.id)
        meta = _workflow_meta(workflow)
        reset = meta.get('ocr_reset')
        audit = session.get(AuditLog, reset.get('audit_id')) if isinstance(reset, dict) else None
        previous = (audit.metadata_json or {}).get('previous') if audit is not None else None
        if (audit is None or audit.target != order.id or audit.action != 'workflow_ocr_selection_reset'
                or not isinstance(previous, dict) or previous.get('revision') != _workflow_revision(workflow)-1
                or _workflow_has_downstream_lineage(workflow) or meta.get('ocr_job_id')):
            return None, 'ocr_reset_restore_conflict'
        active = session.query(OcrJob.id).filter(OcrJob.order_id==order.id,
            or_(OcrJob.status.is_(None),OcrJob.status.notin_(('done','completed','success','failed','error','cancelled','canceled','stopped')))).first()
        if active:
            return None, 'ocr_reset_execution_active'
        retained = {}
        for key, model in (('evidence_run_id',OrderOcrEvidenceRun),('draft_id',OrderSheetDraft),
                ('confirmed_snapshot_id',OrderConfirmedSnapshot),('bagging_result_id',OrderBaggingResult),
                ('output_bundle_id',OrderOutputBundle)):
            identity = previous.get(key)
            row = session.get(model, identity) if identity else None
            if identity and (row is None or row.order_id != order.id):
                return None, 'ocr_reset_restore_conflict'
            retained[key] = row
        draft, confirmed = retained['draft_id'], retained['confirmed_snapshot_id']
        if draft is not None and draft.base_evidence_run_id != previous.get('evidence_run_id'):
            return None, 'ocr_reset_restore_conflict'
        if confirmed is not None and (confirmed.draft_id not in (None,previous.get('draft_id'))
                or confirmed.saved_sheet_id not in (None,previous.get('draft_id'))
                or confirmed.bagging_result_id != previous.get('bagging_result_id')
                or confirmed.output_bundle_id != previous.get('output_bundle_id')):
            return None, 'ocr_reset_restore_conflict'
        snapshot = previous.get('workflow')
        if isinstance(snapshot, dict):
            if snapshot.get('order_id') != order.id or snapshot.get('template_version_id') != workflow.template_version_id:
                return None, 'ocr_reset_restore_conflict'
            for key in ('state','headline','primary_action','secondary_actions_json','blockers_json','warnings_json','confidence_band'):
                setattr(workflow,key,copy.deepcopy(snapshot[key]))
            meta = _workflow_meta(workflow)
            order.status = previous['order_status']
        else:
            # Version-one audits can restore a frozen confirmed snapshot, not
            # invent the missing approval/editor state of an unfinished order.
            if previous.get('state') != 'confirmed' or confirmed is None or draft is None:
                return None, 'ocr_reset_restore_conflict'
            workflow.state, workflow.headline, workflow.primary_action = 'confirmed','注文が確定されました',None
            workflow.blockers_json, workflow.warnings_json = [], []
            order.status = '確定'
        for key in ('ocr_job_id','ocr_job_attempt_id','latest_ocr_result_id','bagging_result_id','output_bundle_id'):
            meta[key] = previous.get(key)
        meta['bagging_result'] = meta['output_bundle'] = None
        meta.pop('ocr_reset',None)
        meta.pop('bagging_input_proof',None)
        _clear_pre_save_checks(meta)
        workflow.evidence_run_id = previous.get('evidence_run_id')
        workflow.draft_id = previous.get('draft_id')
        workflow.confirmed_snapshot_id = previous.get('confirmed_snapshot_id')
        workflow.last_transition_at = _now()
        current = session.get(OrderCurrentState,order.id)
        if current is not None:
            current.draft_id = previous.get('current_draft_id')
            current.evidence_run_id = previous.get('current_evidence_run_id')
        _write_workflow_meta(workflow,meta)
        error = _finalize_workflow_mutation(session,workflow)
        if error:
            return None,error
        from src.services.initial_saved_import_service import reopen_reset_binding
        reopen_reset_binding(session,order.id,audit)
        session.add(AuditLog(id='AUD'+uuid4().hex,actor=actor,action='workflow_ocr_selection_restored',
            target=order.id,fac=order.facility_code,wek=order.week_code,
            metadata_json={'reset_audit_id':audit.id,'restored_revision':_workflow_revision(workflow)},created_at=_now()))
        return _serialize_workflow(workflow),None



@workflow_command
def delete_ocr_result(order_id: str, ocr_result_id: str) -> tuple[dict[str, Any] | None, str | None]:
    normalized_ocr_result_id = _normalize_id(ocr_result_id)
    if not normalized_ocr_result_id:
        return None, "ocr_result_id_required"

    with session_scope() as session:
        order, error = _get_order_or_error(session, order_id)
        if error:
            return None, error
        ocr_result = session.get(OrderOcrEvidenceRun, normalized_ocr_result_id)
        if ocr_result is None or ocr_result.order_id != order.id:
            return None, "ocr_result_not_found"
        has_history = session.query(or_(*(
            session.query(model.id).filter(source == normalized_ocr_result_id).exists()
            for model, source in (
                (OrderSheetDraft, OrderSheetDraft.base_evidence_run_id),
                (OrderSheetPatchCandidate, OrderSheetPatchCandidate.base_evidence_run_id),
                (OrderBaggingResult, OrderBaggingResult.source_ocr_result_id),
                (OrderOutputBundle, OrderOutputBundle.source_ocr_result_id),
            )
        ))).scalar()
        if has_history:
            return None, "ocr_result_saved_history_conflict"
        workflow = _get_or_create_workflow(session, order.id)
        if workflow.evidence_run_id == normalized_ocr_result_id:
            workflow.draft_id = None
            workflow.confirmed_snapshot_id = None
            session.flush()
            _delete_downstream_after_ocr_change(session, order.id)
            workflow.evidence_run_id = None
            workflow.draft_id = None
            workflow.confirmed_snapshot_id = None
            meta = _workflow_meta(workflow)
            workflow.state = (
                "context_confirmed"
                if _workflow_meta_has_confirmed_context(meta) and _workflow_meta_has_resolved_template(meta)
                else "uploaded"
            )
            workflow.headline = "正解OCRが削除されました。OCRを再実行してください"
            workflow.primary_action = "run_ocr"
            workflow.blockers_json = []
            workflow.warnings_json = []
            meta["bagging_result_id"] = None
            meta["output_bundle_id"] = None
            _write_workflow_meta(workflow, meta)
        session.delete(ocr_result)
        workflow.last_transition_at = _now()
        revision_error = _finalize_workflow_mutation(session, workflow)
        if revision_error:
            return _serialize_workflow(workflow), revision_error
        return _serialize_workflow(workflow), None



@workflow_command
def save_facility_template_columns(
    order_id: str,
    columns: list[dict[str, Any]] | None,
) -> tuple[dict[str, Any] | None, str | None]:
    with session_scope() as session:
        order, order_error = _get_order_or_error(session, order_id)
        if order_error:
            return None, order_error
        result, error = facility_template_version_service.save_columns_for_order(
            session,
            order=order,
            columns=columns,
            actor="workflow-v2-facility-template-columns",
        )
        return result, error
