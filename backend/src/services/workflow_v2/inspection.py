"""Inspection implementation for order_workflow_v2_service."""
from __future__ import annotations
from .commands import Any

from . import commands as state
from .commands import (
    OrderOcrEvidenceRun,
    OrderSheetDraft,
    ocr_evidence_service,
    read_history,
    read_history_summary,
    retain_read_models,
    session_scope,
)
from .commands import (
    _get_order_or_error,
    _get_workflow_readonly,
    _inspection_call,
    _inspection_next,
    _measure_inspection,
    _normalize_id,
    _pre_save_status_for_sheet,
    _recover_confirmed_artifacts_from_snapshot,
    _selected_workflow_template_error,
    _serialize_datetime,
    _serialize_uninitialized_workflow,
    _serialize_workflow_checked,
    _stable_json_hash,
    _workflow_meta,
    _workflow_meta_with_step4_artifacts,
    _workflow_pre_save_checks,
    _workflow_read_projection,
    _workflow_revision,
)
from .ocr_selection import (
    _project_ocr_candidates,
    _serialize_ocr_result,
)
from .sheet import (
    _anomaly_review_for_sheet,
    _saved_sheet_with_target_cell_map,
)


@_measure_inspection
def get_inspection(order_id: str, *, include_ocr_results: bool = False, history_details: bool = True, include_order_header: bool = False) -> tuple[dict[str, Any] | None, str | None]:
    from src.services.canonical_ocr_artifact_service import _EvidenceAnalysis
    analysis = _EvidenceAnalysis()
    with session_scope() as session, session.no_autoflush, retain_read_models(session), \
            ocr_evidence_service._EvidenceReadOperation(session) as read_operation:
        _inspection_next("order")
        order, error = _get_order_or_error(session, order_id)
        if error:
            return None, error
        _inspection_next("workflow_template")
        workflow = _get_workflow_readonly(session, order.id)
        if workflow is not None:
            template_error = _selected_workflow_template_error(session, order, workflow)
            if template_error:
                return None, template_error
        _inspection_next("history_query")
        ocr_results = read_history(session, order.id) if history_details else read_history_summary(session, order.id)
        selected_evidence = None
        from src.services.recognition_acceptance_service import KEY
        for index, row in enumerate(ocr_results):
            selected = workflow is not None and row.id == workflow.evidence_run_id
            accepted = history_details and KEY in (getattr(row, "artifact_manifest_json", None) or {})
            if selected or accepted:
                canonical = session.get(OrderOcrEvidenceRun, row.id)
                if canonical is None or canonical.order_id != order.id:
                    return None, "ocr_result_not_found"
                ocr_results[index] = canonical
                if selected:
                    selected_evidence = canonical
        _inspection_next("saved_sheet", count=len(ocr_results))
        saved_sheet = None
        saved_sheet_hash = ""
        if workflow is not None and workflow.draft_id:
            draft = session.get(OrderSheetDraft, workflow.draft_id)
            if draft is not None and draft.order_id == order.id:
                evidence_payload = None
                evidence_id = _normalize_id(draft.base_evidence_run_id)
                if evidence_id:
                    evidence = session.get(OrderOcrEvidenceRun, evidence_id)
                    if evidence is not None and evidence.order_id == order.id and isinstance(evidence.payload_json, dict):
                        evidence_payload = evidence.payload_json
                saved_sheet = _saved_sheet_with_target_cell_map(
                    order=order,
                    workflow=workflow,
                    saved_sheet=draft,
                    evidence_payload=evidence_payload,
                )
                saved_sheet_payload = saved_sheet.get("sheet") if isinstance(saved_sheet, dict) else None
                saved_sheet_hash = _stable_json_hash(saved_sheet_payload) if isinstance(saved_sheet_payload, dict) else ""
        _inspection_next("artifacts")
        inspection_meta = (
            _recover_confirmed_artifacts_from_snapshot(
                order=order,
                workflow=workflow,
                meta=_workflow_meta_with_step4_artifacts(session, workflow),
                session=session,
                saved_sheet=draft if workflow is not None and workflow.draft_id else None,
            )
            if workflow is not None
            else {}
        )
        _inspection_next("response_serialization")
        current_anomaly_review = _anomaly_review_for_sheet(
            _workflow_meta(workflow), draft.draft_sheet_json if workflow.draft_id and draft is not None else None,
        ) if workflow is not None else None
        if workflow is not None:
            checked_workflow = _inspection_call(
                "workflow_serialize", _serialize_workflow_checked, session,
                order=order, workflow=workflow,
                _analysis=analysis,
                _read_context=(order, workflow),
                _read_operation=read_operation,
            )
        else:
            checked_workflow = _inspection_call(
                "workflow_serialize", _serialize_uninitialized_workflow, order,
            )
        result = {
            "order_id": order.id,
            "source": "workflow_v2_inspection",
            "workflow": _workflow_read_projection(
                session, order, workflow,
                _analysis=analysis, _checked_workflow=checked_workflow,
                _read_operation=read_operation,
            ),
            "ocr_results": [
                _inspection_call(
                    "ocr_row_serialize", _serialize_ocr_result, row, selected=row.id == (workflow.evidence_run_id if workflow is not None else None),
                    _analysis=analysis if workflow is not None and row.id == workflow.evidence_run_id else _EvidenceAnalysis(),
                    include_execution_details=history_details,
                    _read_operation=read_operation if workflow is not None and row.id == workflow.evidence_run_id else None,
                )
                if history_details or (workflow is not None and row.id == workflow.evidence_run_id)
                else {
                    "ocr_result_id": row.id,
                    "order_id": row.order_id,
                    "template_version_id": row.template_version_id,
                    "schema_version": row.schema_version,
                    "producer_version": row.producer_version,
                    "source": row.source,
                    "status": row.status,
                    "selected": False,
                    "artifact_digest": row.artifact_digest,
                    "created_at": _serialize_datetime(row.created_at),
                    "detail_state": "not_loaded",
                }
                for row in ocr_results
            ],
            "saved_sheet": saved_sheet,
            "artifact_lineage": {
                "selected_ocr_result_id": workflow.evidence_run_id if workflow is not None else None,
                "saved_sheet_id": workflow.draft_id if workflow is not None else None,
                "confirmed_snapshot_id": workflow.confirmed_snapshot_id if workflow is not None else None,
                "bagging_result_id": (
                    inspection_meta.get("bagging_result_id") if workflow is not None else None
                ),
                "anomaly_review_id": (
                    _workflow_meta(workflow).get("anomaly_review_id") if workflow is not None else None
                ),
                "output_bundle_id": (
                    inspection_meta.get("output_bundle_id") if workflow is not None else None
                ),
            },
            "bagging_result": inspection_meta.get("bagging_result") if workflow is not None else None,
            "anomaly_review": current_anomaly_review,
            "pre_save_checks": _workflow_pre_save_checks(_workflow_meta(workflow)) if workflow is not None else {},
            "pre_save_status": (
                _pre_save_status_for_sheet(_workflow_meta(workflow), saved_sheet_hash)
                if workflow is not None and saved_sheet_hash
                else None
            ),
            "output_bundle": inspection_meta.get("output_bundle") if workflow is not None else None,
        }
        if include_order_header:
            from src.services.order_serialization_service import serialize_workflow_order_header
            result["order_header"] = serialize_workflow_order_header(order)
        if include_ocr_results:
            _inspection_next("candidate_projection")
            serialized_rows = {row.id: serialized for row, serialized in zip(ocr_results, result["ocr_results"])}
            candidates, error = _project_ocr_candidates(
                session, order=order, workflow=workflow, rows=ocr_results, serialized_rows=serialized_rows,
                _analysis=analysis, checked_workflow=checked_workflow if workflow is not None else None,
                _read_operation=read_operation,
            )
            if error:
                return None, error
            result["ocr_candidates"] = candidates
        _inspection_next("session_exit")
        return result, None



def get_inspection_detail(order_id: str, evidence_id: str) -> tuple[dict[str, Any] | None, str | None]:
    with session_scope() as session, session.no_autoflush, retain_read_models(session):
        order, error = _get_order_or_error(session, order_id)
        if error:
            return None, error
        workflow = _get_workflow_readonly(session, order.id)
        if workflow is not None:
            template_error = _selected_workflow_template_error(session, order, workflow)
            if template_error:
                return None, template_error
        row = session.query(OrderOcrEvidenceRun).filter(
            OrderOcrEvidenceRun.order_id == order.id, OrderOcrEvidenceRun.id == evidence_id,
        ).one_or_none()
        if row is None:
            return None, "ocr_result_not_found"
        result = _serialize_ocr_result(
            row, selected=workflow is not None and row.id == workflow.evidence_run_id,
        )
        result["workflow_revision"] = _workflow_revision(workflow) if workflow is not None else 0
        return result, None
