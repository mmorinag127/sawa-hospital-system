"""Confirmation implementation for order_workflow_v2_service."""
from __future__ import annotations
from .commands import Any

from . import commands as state
from .commands import (
    MENU_AMOUNT_UNRESOLVED,
    OrderConfirmedSnapshot,
    OrderLine,
    OrderSheetDraft,
    candidate_menu_amount_resolution,
    copy,
    hashlib,
    json,
    order_output_artifact_service,
    session_scope,
)
from .commands import (
    _finalize_workflow_mutation,
    _get_or_create_workflow,
    _get_order_or_error,
    _get_order_service_module,
    _get_workflow,
    _new_id,
    _normalize_id,
    _now,
    _require_existing_workflow_template_version,
    _restore_bagging_write_input,
    _serialize_workflow,
    _workflow_meta,
    _workflow_meta_with_step4_artifacts,
    _workflow_revision,
    _write_workflow_meta,
    workflow_command,
)
from .materialization import (
    _bagging_result_has_excluded_materialization_lines,
    _build_output_bundle_payload,
    _canonical_payload_digest,
    _current_bagging_result,
    _order_line_digest,
    _serialize_materialized_order_line,
)


def _prepare_output_review(order_id: str) -> tuple[dict[str, Any] | None, str | None]:
    with session_scope() as session:
        order, error = _get_order_or_error(session, order_id)
        if error:
            return None, error
        workflow = _get_or_create_workflow(session, order.id)
        bagging_result = _current_bagging_result(session, workflow)
        if not bagging_result:
            return None, "bagging_result_required"
        if _bagging_result_has_excluded_materialization_lines(bagging_result):
            return None, "bagging_result_stale_template_columns"
        workflow_template_version_id, template_error = _require_existing_workflow_template_version(
            session, order=order, workflow=workflow, meta=_workflow_meta(workflow),
        )
        if template_error:
            return None, template_error
        bagging_template_version_id = _normalize_id(bagging_result.get("template_version_id"))
        if workflow_template_version_id and bagging_template_version_id != workflow_template_version_id:
            return None, "bagging_result_template_mismatch"
        output_bundle = _build_output_bundle_payload(order=order, bagging_result=bagging_result)
        order_output_artifact_service.save_output_bundle_artifact(session, payload=output_bundle)
        meta = _workflow_meta(workflow)
        meta["output_bundle_id"] = output_bundle["output_bundle_id"]
        meta["output_bundle"] = None
        _write_workflow_meta(workflow, meta)
        workflow.state = "output_review"
        workflow.headline = "出力内容を確認してください"
        workflow.primary_action = "final_confirm"
        workflow.blockers_json = []
        workflow.warnings_json = []
        workflow.last_transition_at = _now()
        revision_error = _finalize_workflow_mutation(session, workflow)
        if revision_error:
            return {"workflow": _serialize_workflow(workflow)}, revision_error
        return {
            "workflow": _serialize_workflow(workflow),
            "bagging_result": bagging_result,
            "output_bundle": output_bundle,
        }, None



@workflow_command
def confirm_bagging(order_id: str) -> tuple[dict[str, Any] | None, str | None]:
    return _prepare_output_review(order_id)



@workflow_command
def prepare_output_review(order_id: str) -> tuple[dict[str, Any] | None, str | None]:
    return _prepare_output_review(order_id)



@workflow_command
def final_confirm(
    order_id: str, *, confirmed_by: str | None = None
) -> tuple[dict[str, Any] | None, str | None]:
    with session_scope() as session:
        order, error = _get_order_or_error(session, order_id)
        if error:
            return None, error
        workflow = _get_workflow(session, order.id)
        if workflow is None:
            return None, "output_review_required"
        meta = _workflow_meta_with_step4_artifacts(session, workflow)
        output_bundle = meta.get("output_bundle") if isinstance(meta.get("output_bundle"), dict) else None
        bagging_result = meta.get("bagging_result") if isinstance(meta.get("bagging_result"), dict) else None
        if not output_bundle:
            return None, "output_review_required"
        if _bagging_result_has_excluded_materialization_lines(bagging_result):
            return None, "bagging_result_stale_template_columns"
        if not workflow.draft_id:
            return None, "saved_sheet_required"
        draft = session.get(OrderSheetDraft, workflow.draft_id)
        if draft is None or draft.order_id != order.id:
            return None, "saved_sheet_missing"
        workflow_template_version_id, template_error = _require_existing_workflow_template_version(
            session, order=order, workflow=workflow, meta=meta,
        )
        if template_error:
            return None, template_error
        draft_template_version_id = _normalize_id(draft.template_version_id)
        if workflow_template_version_id and draft_template_version_id != workflow_template_version_id:
            return None, "saved_sheet_template_mismatch"
        bagging_template_version_id = _normalize_id(bagging_result.get("template_version_id")) if isinstance(bagging_result, dict) else None
        output_template_version_id = _normalize_id(output_bundle.get("template_version_id")) if isinstance(output_bundle, dict) else None
        output_source_bagging_result_id = _normalize_id(output_bundle.get("source_bagging_result_id")) if isinstance(output_bundle, dict) else None
        bagging_result_id = _normalize_id(bagging_result.get("bagging_result_id")) if isinstance(bagging_result, dict) else None
        output_source_saved_sheet_id = _normalize_id(output_bundle.get("source_saved_sheet_id")) if isinstance(output_bundle, dict) else None
        bagging_source_saved_sheet_id = _normalize_id(bagging_result.get("source_saved_sheet_id")) if isinstance(bagging_result, dict) else None
        if workflow_template_version_id and bagging_template_version_id != workflow_template_version_id:
            return None, "bagging_result_template_mismatch"
        if workflow_template_version_id and output_template_version_id != workflow_template_version_id:
            return None, "output_bundle_template_mismatch"
        if not bagging_result_id or output_source_bagging_result_id != bagging_result_id:
            return None, "output_bundle_source_mismatch"
        if output_source_saved_sheet_id and output_source_saved_sheet_id != draft.id:
            return None, "output_bundle_source_mismatch"
        if bagging_source_saved_sheet_id and bagging_source_saved_sheet_id != draft.id:
            return None, "bagging_result_source_mismatch"
        materialization_candidate = bagging_result.get("materialization_candidate") if isinstance(bagging_result, dict) else None
        if not isinstance(materialization_candidate, dict):
            return None, "output_bundle_materialization_missing"
        output_materialization_digest = _normalize_id(output_bundle.get("materialization_digest"))
        if output_materialization_digest:
            actual_materialization_digest = _canonical_payload_digest(materialization_candidate)
            if actual_materialization_digest != output_materialization_digest:
                return None, "output_bundle_materialization_mismatch"
        materialization_error = _normalize_id(materialization_candidate.get("error"))
        if materialization_error:
            return None, materialization_error
        if not materialization_candidate.get("lines"):
            return None, "draft_lines_empty"
        if candidate_menu_amount_resolution(order, materialization_candidate)["status"] == "unresolved":
            return None, MENU_AMOUNT_UNRESOLVED
        order_service_module = _get_order_service_module()
        proof = meta.get("bagging_input_proof")
        captured = _restore_bagging_write_input(proof, _workflow_revision(workflow))
        if captured is None or proof.get("bagging_result_id") != bagging_result_id or proof.get("materialization_digest") != _canonical_payload_digest(materialization_candidate):
            return None, "bagging_input_proof_missing"
        materialization_candidate = copy.deepcopy(materialization_candidate)
        materialization_candidate["synchronous_write_input"] = captured
        try:
            order_service_module._materialize_confirmed_lines_from_candidate(  # noqa: SLF001
                session,
                order,
                materialization_candidate,
            )
        except Exception as exc:  # noqa: BLE001
            session.rollback()
            return None, f"saved_sheet_materialization_failed:{exc}"
        session.flush()
        materialized_lines = (
            session.query(OrderLine)
            .filter(OrderLine.order_id == order.id)
            .order_by(OrderLine.date, OrderLine.daypart, OrderLine.menu_name, OrderLine.id)
            .all()
        )
        for line in materialized_lines:
            line.line_digest = _order_line_digest(line)
        order.status = "確定"
        invalidate_orders_cache = getattr(order_service_module, "_invalidate_orders_cache", None)
        if callable(invalidate_orders_cache):
            invalidate_orders_cache()
        snapshot_json = {
            "source": "workflow_v2",
            "order_id": order.id,
            "template_version_id": draft_template_version_id or workflow_template_version_id or None,
            "selected_ocr_result_id": workflow.evidence_run_id,
            "saved_sheet_id": draft.id,
            "saved_sheet": draft.draft_sheet_json if isinstance(draft.draft_sheet_json, dict) else {},
            "bagging_result": bagging_result,
            "output_bundle": output_bundle,
            "materialization_candidate": materialization_candidate,
            "order_lines": [_serialize_materialized_order_line(line) for line in materialized_lines],
        }
        digest = hashlib.sha256(
            json.dumps(snapshot_json, ensure_ascii=False, sort_keys=True).encode("utf-8")
        ).hexdigest()
        snapshot = OrderConfirmedSnapshot(
            id=_new_id("OCS"),
            order_id=order.id,
            template_version_id=draft_template_version_id or workflow_template_version_id or None,
            draft_id=draft.id,
            saved_sheet_id=draft.id,
            bagging_result_id=bagging_result_id,
            output_bundle_id=_normalize_id(output_bundle.get("output_bundle_id")),
            snapshot_digest=digest,
            snapshot_json=snapshot_json,
            confirmed_by=_normalize_id(confirmed_by) or None,
            confirmed_at=_now(),
            created_at=_now(),
        )
        session.add(snapshot)
        session.flush()
        for line in materialized_lines:
            line.confirmed_snapshot_id = snapshot.id
        output_bundle = {**output_bundle, "confirmed_snapshot_id": snapshot.id}
        order_output_artifact_service.replace_output_bundle_payload(
            session,
            artifact_id=_normalize_id(output_bundle.get("output_bundle_id")) or "",
            payload=output_bundle,
            expected_order_id=order.id,
        )
        meta.pop("bagging_input_proof", None)
        meta["output_bundle"] = None
        _write_workflow_meta(workflow, meta)
        workflow.confirmed_snapshot_id = snapshot.id
        workflow.state = "confirmed"
        workflow.headline = "注文が確定されました"
        workflow.primary_action = None
        workflow.blockers_json = []
        workflow.warnings_json = []
        workflow.last_transition_at = _now()
        revision_error = _finalize_workflow_mutation(session, workflow)
        if revision_error:
            return _serialize_workflow(workflow), revision_error
        return {
            "workflow": _serialize_workflow(workflow),
            "confirmed_snapshot_id": snapshot.id,
            "snapshot_digest": digest,
        }, None
