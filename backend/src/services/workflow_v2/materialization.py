"""Materialization implementation for order_workflow_v2_service."""
from __future__ import annotations
from .commands import Any
from .commands import Order
from .commands import OrderLine
from .commands import OrderWorkflowState

from . import commands as state
from .commands import (
    MENU_AMOUNT_UNRESOLVED,
    MenuReadUnresolved,
    OrderSheetDraft,
    candidate_menu_amount_resolution,
    copy,
    date,
    datetime,
    hashlib,
    json,
    logger,
    order_output_artifact_service,
    session_scope,
)
from .commands import (
    _build_materialization_candidate_for_saved_sheet,
    _build_order_payload_for_outputs,
    _finalize_workflow_mutation,
    _get_order_or_error,
    _get_workflow,
    _new_id,
    _normalize_id,
    _now,
    _require_existing_workflow_template_version,
    _serialize_workflow,
    _workflow_meta,
    _workflow_meta_with_step4_artifacts,
    _workflow_revision,
    _write_workflow_meta,
    workflow_command,
)


def _numeric_value(value: object) -> float | None:
    if value is None:
        return None
    text = str(value).strip().translate(str.maketrans("０１２３４５６７８９．", "0123456789."))
    if not text:
        return None
    try:
        return float(text)
    except ValueError:
        return None



def _canonical_payload_json(payload: object) -> str:
    def supported_date(value):
        if type(value) in (date, datetime):
            return value.isoformat()
        raise TypeError(f"Unsupported canonical payload type: {type(value).__name__}")

    return json.dumps(payload, ensure_ascii=False, sort_keys=True, default=supported_date, allow_nan=False)



def _canonical_payload_digest(payload: object) -> str:
    return hashlib.sha256(_canonical_payload_json(payload).encode("utf-8")).hexdigest()



class BaggingOutputUnresolved(ValueError):
    pass



def _build_bag_rows_for_candidate(*, order: Order, lines: list[dict[str, Any]], materialization_candidate: dict[str, Any]) -> list[dict[str, Any]]:
    order_payload = _build_order_payload_for_outputs(order=order, lines=lines)
    try:
        from src.services import output_builder  # noqa: PLC0415

        producer_input = {**materialization_candidate, "lines": copy.deepcopy(lines)}
        enriched_lines = output_builder.build_order_lines_for_outputs(order_payload, producer_candidate=producer_input)
        materialization_candidate["output_lines"] = copy.deepcopy(enriched_lines)
        materialization_candidate["output_menu_entries"] = copy.deepcopy(producer_input["output_menu_entries"])
        materialization_candidate["output_source_snapshot"] = copy.deepcopy(producer_input["output_source_snapshot"])
        configured = materialization_candidate["configured_input"]
        label_comparison = output_builder.capture_missing_label_comparison(configured, order.facility_code, enriched_lines)
        if label_comparison is not None:
            materialization_candidate["label_comparison"] = label_comparison
        from sqlalchemy.orm import object_session
        from src.services import computation_cache as cache

        def calculate():
            return output_builder.build_bag_payload_for_materialization(
                order_payload, order_lines=enriched_lines, configured_input=configured, label_comparison=label_comparison,
            )

        owner = object_session(order) if isinstance(order, Order) else None
        if owner is not None and cache.available(owner):
            key = cache.identity("bags/v1", order.id, [order_payload, enriched_lines, configured, label_comparison])
            bag_rows = json.loads(cache.compute(owner, key, lambda: _canonical_payload_json(calculate()).encode()))
        else:
            bag_rows = calculate()
        if not isinstance(bag_rows, list):
            raise BaggingOutputUnresolved("bagging_output_invalid")
        return bag_rows
    except Exception as exc:
        if isinstance(exc, BaggingOutputUnresolved):
            raise
        code = (
            MENU_AMOUNT_UNRESOLVED
            if isinstance(exc, MenuReadUnresolved)
            or (isinstance(exc, ValueError) and str(exc) == "derived_accessory_amount_unresolved")
            else "bagging_output_enrichment_failed"
        )
        import re
        reason = str(exc)
        safe_reason = reason if re.fullmatch(r"[a-z][a-z0-9_]{0,95}", reason) else "non_symbolic_error"
        logger.warning("Bagging output rejected: cause={} class={}", safe_reason,type(exc).__name__)
        raise BaggingOutputUnresolved(code) from exc



def _build_bagging_result_payload(
    *,
    order: Order,
    saved_sheet: OrderSheetDraft,
    materialization_candidate: dict[str, Any],
    processing_input: dict[str, Any] | None = None,
) -> dict[str, Any]:
    if not isinstance(processing_input, dict) or not isinstance(processing_input.get("evidence", {}).get("payload_json"), dict):
        raise BaggingOutputUnresolved("bagging_original_evidence_required")
    if not isinstance(processing_input.get("output_ocr_menu_entries"), list) or not isinstance(processing_input.get("output_ocr_menu_defaults"), dict):
        raise BaggingOutputUnresolved("bagging_original_menu_receipt_required")
    materialization_candidate["output_ocr_menu_entries"] = copy.deepcopy(processing_input["output_ocr_menu_entries"])
    materialization_candidate["output_ocr_menu_defaults"] = copy.deepcopy(processing_input["output_ocr_menu_defaults"])
    lines = [
        line
        for line in (materialization_candidate.get("lines") or [])
        if isinstance(line, dict) and not _is_excluded_aggregation_diet(line.get("diet_type"))
    ]
    quantity_cells = []
    total_quantity = 0.0
    for line_idx, line in enumerate(lines):
        numeric = _numeric_value(line.get("quantity_corrected"))
        if numeric is None:
            numeric = _numeric_value(line.get("quantity_original"))
        if numeric is None:
            continue
        total_quantity += numeric
        quantity_cells.append(
            {
                "line_index": line_idx,
                "source_row_index": line.get("source_row_index"),
                "date": line.get("date"),
                "daypart": line.get("daypart"),
                "menu_name": line.get("menu_name") or "",
                "diet_type": line.get("diet_type"),
                "area_id": line.get("area_id"),
                "quantity": numeric,
            }
        )
    bag_rows = _build_bag_rows_for_candidate(order=order, lines=lines, materialization_candidate=materialization_candidate)
    materialization_digest = _canonical_payload_digest(materialization_candidate)
    return json.loads(_canonical_payload_json({
        "bagging_result_id": _new_id("OBG"),
        "order_id": order.id,
        "source_saved_sheet_id": saved_sheet.id,
        "source_ocr_result_id": saved_sheet.base_evidence_run_id,
        "template_version_id": saved_sheet.template_version_id,
        "status": "ready",
        "materialization_candidate": materialization_candidate,
        "materialization_digest": materialization_digest,
        "summary": {
            "line_count": len(lines),
            "quantity_line_count": len(quantity_cells),
            "total_quantity": total_quantity,
            "bag_row_count": len(bag_rows),
        },
        "quantity_cells": quantity_cells,
        "bag_rows": bag_rows,
        "created_at": _now().isoformat(),
    }))



def _is_excluded_aggregation_diet(diet_type: object) -> bool:
    normalized = str(diet_type or "").strip().lower()
    return normalized in {"placeholder", "unknown"}



def _materialization_candidate_has_excluded_lines(candidate: object) -> bool:
    if not isinstance(candidate, dict):
        return False
    for line in candidate.get("lines") or []:
        if isinstance(line, dict) and _is_excluded_aggregation_diet(line.get("diet_type")):
            return True
    return False



def _bagging_result_has_excluded_materialization_lines(bagging_result: object) -> bool:
    if not isinstance(bagging_result, dict):
        return False
    return _materialization_candidate_has_excluded_lines(bagging_result.get("materialization_candidate"))



def _build_output_bundle_payload(*, order: Order, bagging_result: dict[str, Any]) -> dict[str, Any]:
    materialization_digest = order_output_artifact_service.validate_bagging_receipt(bagging_result)
    return {
        "output_bundle_id": _new_id("OOB"),
        "order_id": order.id,
        "source_bagging_result_id": bagging_result.get("bagging_result_id"),
        "source_saved_sheet_id": bagging_result.get("source_saved_sheet_id"),
        "source_ocr_result_id": bagging_result.get("source_ocr_result_id"),
        "template_version_id": bagging_result.get("template_version_id"),
        "materialization_digest": materialization_digest,
        "status": "review_ready",
        "artifacts": [],
        "created_at": _now().isoformat(),
    }



def _order_line_digest(line: OrderLine) -> str:
    payload = {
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
    return hashlib.sha256(json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()



def _serialize_materialized_order_line(line: OrderLine) -> dict[str, Any]:
    return {
        "id": line.id,
        "line_id": line.line_id,
        "date": line.date.isoformat() if line.date else None,
        "daypart": line.daypart,
        "menu_name": line.menu_name,
        "diet_type": line.diet_type,
        "area_id": line.area_id,
        "bag_type": line.bag_type,
        "quantity_original": line.quantity_original,
        "quantity_corrected": line.quantity_corrected,
        "change_note": line.change_note,
        "line_digest": line.line_digest,
    }



def _current_bagging_result(session: Any, row: OrderWorkflowState) -> dict[str, Any] | None:
    meta = _workflow_meta_with_step4_artifacts(session, row)
    result = meta.get("bagging_result")
    return dict(result) if isinstance(result, dict) else None



@workflow_command
def run_bagging(order_id: str, *, confirm: bool = False) -> tuple[dict[str, Any] | None, str | None]:
    with session_scope() as session:
        order, error = _get_order_or_error(session, order_id)
        if error:
            return None, error
        workflow = _get_workflow(session, order.id)
        if workflow is None or not workflow.draft_id:
            return None, "saved_sheet_required"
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
        materialization_candidate = _build_materialization_candidate_for_saved_sheet(session=session, order=order, saved_sheet=draft)
        if not isinstance(materialization_candidate, dict):
            return None, "saved_sheet_materialization_failed"
        materialization_error = _normalize_id(materialization_candidate.get("error"))
        if materialization_error:
            return None, materialization_error
        if not materialization_candidate.get("lines"):
            return None, "draft_lines_empty"
        resolution = candidate_menu_amount_resolution(order, materialization_candidate)
        if resolution["status"] == "unresolved":
            return resolution, MENU_AMOUNT_UNRESOLVED
        bagging_start_input = materialization_candidate.pop("synchronous_write_input")
        try:
            bagging_result = _build_bagging_result_payload(
                order=order,
                saved_sheet=draft,
                materialization_candidate=materialization_candidate,
                processing_input=bagging_start_input,
            )
            output_bundle = _build_output_bundle_payload(order=order, bagging_result=bagging_result)
        except (BaggingOutputUnresolved, order_output_artifact_service.BaggingReceiptInvalid) as exc:
            return None, str(exc)
        from src.services import output_builder
        try:
            output_builder._validate_output_sources(materialization_candidate["output_source_snapshot"])
            if materialization_candidate.get("label_comparison") is not None:
                output_builder.validate_output_label_comparison(materialization_candidate["label_comparison"])
        except ValueError as exc:
            return None, str(exc)
        order_output_artifact_service.save_bagging_result_artifact(session, payload=bagging_result)
        order_output_artifact_service.save_output_bundle_artifact(session, payload=output_bundle)
        meta = _workflow_meta(workflow)
        from src.services.workflow_attempt_guard_service import bagging_versions
        start = {key: value for key, value in bagging_start_input.items() if key not in {"evidence", "draft"}}
        if start.get("initial_saved_import") is None and isinstance(start.get("input_versions"), dict):
            start["input_versions"] = bagging_versions(start["input_versions"])
        meta["bagging_input_proof"] = {
            "bagging_result_id": bagging_result["bagging_result_id"],
            "materialization_digest": bagging_result["materialization_digest"],
            "owned_revision": _workflow_revision(workflow),
            "start_input": json.loads(json.dumps(start, default=lambda value: value.isoformat())),
        }
        meta["bagging_result_id"] = bagging_result["bagging_result_id"]
        meta["bagging_result"] = None
        meta["anomaly_review_id"] = None
        meta["anomaly_review"] = None
        meta["output_bundle_id"] = output_bundle["output_bundle_id"]
        meta["output_bundle"] = None
        if confirm:
            from .confirmation import confirm_prepared
            # Keep the original revision until the final write fence. No
            # intermediate workflow is visible or committed on failure.
            meta.update(bagging_result=bagging_result, output_bundle=output_bundle)
            result, error = confirm_prepared(session, order, workflow, meta, None)
            if error:
                session.rollback()
            return result, error
        _write_workflow_meta(workflow, meta)
        workflow.state = "output_review"
        workflow.headline = "袋分け結果と出力内容を確認してください"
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
