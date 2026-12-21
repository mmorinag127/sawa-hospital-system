"""Projection implementation for order_workflow_v2_service."""
from __future__ import annotations
from .commands import Any
from .commands import OcrJob
from .commands import Order
from .commands import OrderWorkflowState

from . import commands as state
from .commands import (
    session_scope,
)
from .commands import (
    _finalize_workflow_mutation,
    _get_order_or_error,
    _get_workflow_readonly,
    _normalize_id,
    _now,
    _require_existing_workflow_template_version,
    _workflow_meta,
    _workflow_meta_has_confirmed_context,
    _workflow_revision,
    _workflow_template_version_identity,
    _write_workflow_meta,
    get_workflow_readonly,
)


def _workflow_meta_has_resolved_template(meta: dict[str, Any]) -> bool:
    return bool(_normalize_id(meta.get("template_version_id")))



def _workflow_v2_projection_context_error(meta: dict[str, Any]) -> str | None:
    if not _workflow_meta_has_confirmed_context(meta):
        return "context_not_confirmed"
    if not _workflow_meta_has_resolved_template(meta):
        return "template_version_required"
    return None



def workflow_has_confirmed_ocr_context(workflow: dict[str, Any] | None) -> bool:
    if not isinstance(workflow, dict):
        return False
    meta = {
        "facility_id": workflow.get("facility_id"),
        "week_start": workflow.get("week_start"),
        "week_end": workflow.get("week_end"),
        "template_version_id": workflow.get("template_version_id"),
    }
    return _workflow_meta_has_confirmed_context(meta) and _workflow_meta_has_resolved_template(meta)



def _require_workflow_template_version_from_context(
    session: Any,
    *,
    order: Order,
    workflow: OrderWorkflowState,
    meta: dict[str, Any],
    require_confirmed_context: bool = False,
) -> tuple[str | None, str | None]:
    from src.services.initial_saved_import_service import get_binding
    imported = get_binding(session, order.id)
    if imported is not None:
        if imported["snapshot"]["template"] is None:
            return None, "template_version_required"
        return imported["snapshot"]["template"]["id"], None
    if require_confirmed_context:
        context_error = _workflow_v2_projection_context_error(meta)
        if context_error:
            return None, context_error
    template_version_id, identity_error = _workflow_template_version_identity(workflow, meta)
    if identity_error == "template_version_mismatch":
        return None, identity_error
    if template_version_id:
        template_version_id, error = _require_existing_workflow_template_version(
            session, order=order, workflow=workflow, meta=meta,
        )
        if error:
            return None, error
        return template_version_id, None
    if not _workflow_meta_has_confirmed_context(meta):
        return None, "context_not_confirmed"
    if not _workflow_meta_has_resolved_template(meta):
        return None, "template_version_required"
    facility_id = _normalize_id(meta.get("facility_id")) or _normalize_id(order.facility_code)
    if not facility_id:
        return None, "facility_missing"
    return None, "template_version_required"



def _ensure_ocr_job_lineage(
    job: OcrJob | None,
    *,
    order_id: str,
    template_version_id: str,
) -> str | None:
    if job is None:
        return "ocr_job_not_found"
    normalized_order_id = _normalize_id(order_id)
    normalized_template_version_id = _normalize_id(template_version_id)
    if not normalized_template_version_id:
        return "template_version_required"
    job_order_id = _normalize_id(job.order_id)
    if job_order_id and job_order_id != normalized_order_id:
        return "ocr_job_order_mismatch"
    job_template_version_id = _normalize_id(job.template_version_id)
    if job_template_version_id and job_template_version_id != normalized_template_version_id:
        return "template_version_mismatch"
    job.order_id = normalized_order_id
    job.template_version_id = normalized_template_version_id
    return None



def _apply_template_lineage_blocker(
    workflow: OrderWorkflowState, error: str | None, *, invalidate_sources: bool = True,
) -> None:
    normalized_error = _normalize_id(error)
    if not normalized_error:
        return
    if normalized_error == "facility_template_unresolved":
        workflow.state = "facility_template_unresolved"
        workflow.headline = "施設テンプレートが未登録または無効です"
        workflow.primary_action = "register_facility_template"
    elif normalized_error == "template_version_required":
        workflow.state = "template_version_required"
        workflow.headline = "施設テンプレートの版が未確定です。Step1で施設テンプレートを確定してください"
        workflow.primary_action = "confirm_context"
    elif normalized_error == "template_version_mismatch":
        workflow.state = "template_version_mismatch"
        workflow.headline = "施設テンプレートが変更されています。OCRを再実行してください"
        workflow.primary_action = "run_ocr"
    elif normalized_error == "ocr_job_not_found":
        workflow.state = "ocr_job_not_found"
        workflow.headline = "OCRジョブが見つかりません。Step1から再実行してください"
        workflow.primary_action = "run_ocr"
    elif normalized_error == "ocr_job_order_mismatch":
        workflow.state = "ocr_job_order_mismatch"
        workflow.headline = "OCRジョブの注文紐づけが一致しません。Step1から再実行してください"
        workflow.primary_action = "run_ocr"
    elif normalized_error == "legacy_ocr_evidence_not_selectable":
        workflow.state = "legacy_ocr_evidence_not_selectable"
        workflow.headline = "旧キャッシュ由来のOCR結果は正解にできません。OCRを再実行してください"
        workflow.primary_action = "run_ocr"
    elif normalized_error == "facility_template_ambiguous":
        workflow.state = "facility_template_ambiguous"
        workflow.headline = "施設テンプレートが複数有効です。管理画面で一つに確定してください"
        workflow.primary_action = "register_facility_template"
    else:
        workflow.state = normalized_error
        workflow.headline = normalized_error
        workflow.primary_action = "confirm_context"
    if invalidate_sources:
        workflow.evidence_run_id = None
        workflow.draft_id = None
        workflow.confirmed_snapshot_id = None
    workflow.blockers_json = [normalized_error]
    workflow.warnings_json = []
    workflow.last_transition_at = _now()



def _finalize_workflow_blocker(
    session: Any,
    workflow: OrderWorkflowState,
    blocker: str,
) -> str | None:
    """Persist a canonical blocker transition with its own CAS revision."""
    _apply_template_lineage_blocker(workflow, blocker)
    _write_workflow_meta(workflow, _workflow_meta(workflow))
    return _finalize_workflow_mutation(session, workflow)



def _workflow_has_downstream_lineage(row: OrderWorkflowState) -> bool:
    meta = _workflow_meta(row)
    return bool(
        row.evidence_run_id
        or row.draft_id
        or row.confirmed_snapshot_id
        or _normalize_id(meta.get("latest_ocr_result_id"))
        or _normalize_id(meta.get("bagging_result_id"))
        or _normalize_id(meta.get("output_bundle_id"))
        or isinstance(meta.get("bagging_result"), dict)
        or isinstance(meta.get("output_bundle"), dict)
    )



def get_workflow_references(order_id: str):
    """Identifiers for matching a separately validated sheet, never a decision."""
    with session_scope() as session, session.no_autoflush:
        order, error = _get_order_or_error(session, order_id)
        if error:
            return None, error
        row = _get_workflow_readonly(session, order.id)
        if row is None:
            return None, "workflow_not_initialized"
        workflow = state._serialize_workflow(row, session=session)
        fields = ("order_id", "revision", "selected_ocr_result_id", "saved_sheet_id",
                  "facility_id", "week_start", "week_end", "template_id", "template_version_id",
                  "template_source", "quad_override", "row_axis_override",
                  "recognition_override_invalidation", "expanded_cell_copy_mode")
        return {**{k: workflow[k] for k in fields}, "validation_state": "references_only"}, None


def get_workflow(order_id: str) -> tuple[dict[str, Any] | None, str | None]:
    return get_workflow_readonly(order_id)



def get_ocr_progress(order_id: str) -> tuple[dict[str, Any] | None, str | None]:
    """Return only the recorded OCR job identity and progress for one workflow."""
    with session_scope() as session, session.no_autoflush:
        order, error = _get_order_or_error(session, order_id)
        if error:
            return None, error
        workflow = _get_workflow_readonly(session, order.id)
        if workflow is None:
            return {
                "order_id": order.id,
                "workflow_revision": 0,
                "state": "not_initialized",
                "ocr_job": None,
                "common_job_status": None,
                "validation_state": "references_only",
            }, None
        from src.services.workflow_display_read_service import _job_summary
        job, error, common = _job_summary(session, order, workflow, _workflow_meta(workflow, copy_meta=False))
        if error:
            return None, error
        if job is not None and common is None:
            return None, "ocr_job_ownership_mismatch"
        return {
            "order_id": order.id,
            "workflow_revision": _workflow_revision(workflow),
            "state": workflow.state,
            "ocr_job": job,
            "common_job_status": common,
            "validation_state": "references_only",
        }, None
