"""Accepted inputs implementation for output_builder."""
from src.services.order_flow import OrderSource
from .state import Path

from . import state as state
from .state import (
    FacilityTemplateVersion,
    Order,
    OrderBaggingResult,
    OrderConfirmedSnapshot,
    OrderOcrEvidenceRun,
    OrderOutputBundle,
    OrderSheetDraft,
    OrderWorkflowState,
    deepcopy,
    local_directory,
    order_service,
    select,
    session_scope,
    uuid4,
)
from .normalization import (
    _accepted_bagging_start_input,
    _accepted_output_candidate,
    _validate_accepted_confirmed_receipt,
    _workflow_v2_materialization_candidate,
)


def _capture_accepted_output_read(order_id: str, session) -> dict:
    """Persisted publication receipt only; never recapture processing inputs."""
    from src.models.order import OrderLine
    from src.models.order_version import OrderVersion
    from src.models.document import OrderDocument
    from src.models.uploaded_pdf import UploadedPdf
    from src.models.order_ocr_cache import OrderOcrCache

    order = order_service.get_order_for_output_read(order_id, read_session=session)
    if not order:
        raise ValueError("order not found")
    candidate = _accepted_output_candidate(order, write_session=session)
    workflow = session.get(OrderWorkflowState, order_id)
    sources = {}
    queries = (
        (Order, Order.id == order_id),
        (OrderLine, OrderLine.order_id == order_id),
        (OrderWorkflowState, OrderWorkflowState.order_id == order_id),
        (OrderSheetDraft, OrderSheetDraft.id == workflow.draft_id),
        (OrderOcrEvidenceRun, OrderOcrEvidenceRun.id == workflow.evidence_run_id),
        (OrderOcrCache, OrderOcrCache.order_id == order_id),
        (FacilityTemplateVersion, FacilityTemplateVersion.id == workflow.template_version_id),
        (OrderVersion, OrderVersion.order_id == order_id),
        (OrderDocument, OrderDocument.id == order.get("document_id")),
        (UploadedPdf, UploadedPdf.current_order_id == order_id),
        (OrderBaggingResult, OrderBaggingResult.order_id == order_id),
        (OrderOutputBundle, OrderOutputBundle.order_id == order_id),
        (OrderConfirmedSnapshot, OrderConfirmedSnapshot.id == workflow.confirmed_snapshot_id),
    )
    for model, predicate in queries:
        table = model.__table__
        rows = session.execute(select(table).where(predicate).order_by(*table.primary_key.columns)).mappings().all()
        sources[table.name] = order_service._json_snapshot([dict(row) for row in rows])
    return {"order": deepcopy(order), "candidate": candidate, "persisted_sources": sources}



def _capture_output_adoption(order_id: str, session) -> dict:
    original = order_service._capture_synchronous_cache_write_input(order_id, write_session=session)
    if original is None:
        raise ValueError("output original ownership input missing")
    order = order_service.get_order_for_output_read(order_id, read_session=session)
    if not order:
        raise ValueError("order not found")
    candidate = _accepted_output_candidate(order, write_session=session)
    origin = _accepted_output_origin(session, order_id, original, candidate)
    receipts = session.execute(select(OrderBaggingResult).where(OrderBaggingResult.order_id == order_id).order_by(OrderBaggingResult.id)).scalars().all()
    return {"order": deepcopy(order), "write_input": deepcopy(original), "candidate": candidate, "accepted_origin": origin, "bagging_receipts": _bagging_receipt_snapshot(receipts)}



def _accepted_output_origin(session, order_id, current_input, candidate, *, lock=False):
    from src.services.workflow_attempt_guard_service import snapshots_equal
    from src.services.initial_saved_import_service import get_binding
    from src.services.initial_saved_source_service import source_receipt
    imported = get_binding(session, order_id)
    if imported is not None:
        return source_receipt(imported["snapshot"])
    workflow = session.get(OrderWorkflowState, order_id)
    meta = (workflow.secondary_actions_json or {}).get("workflow_v2", {})
    if workflow.confirmed_snapshot_id:
        query = select(OrderConfirmedSnapshot).where(OrderConfirmedSnapshot.id == workflow.confirmed_snapshot_id)
        if lock and session.bind.dialect.name != "sqlite":
            query = query.with_for_update()
        snapshot = session.execute(query.execution_options(populate_existing=True)).scalar_one_or_none()
        _validate_accepted_confirmed_receipt(session, order_id, meta, snapshot, current_input, candidate)
        return order_service._json_snapshot({column.key: getattr(snapshot, column.key) for column in snapshot.__table__.columns})
    proof, start = _accepted_bagging_start_input(meta, current_input["workflow_revision"], candidate)
    from src.services.workflow_attempt_guard_service import match_bagging_versions
    if not match_bagging_versions(start.get("input_versions"), current_input.get("input_versions")):
        raise ValueError("output original bagging input mismatch")
    for key in ("order_id", "selected_pdf_receipt", "configured_input", "physical_menu_entries", "draft_id", "evidence_run_id"):
        if key not in start or not snapshots_equal(start[key], current_input.get(key)):
            raise ValueError("output original bagging input mismatch")
    if not snapshots_equal(candidate.get("configured_input"), start["configured_input"]):
        raise ValueError("output original bagging configuration mismatch")
    return deepcopy(proof)



def _bagging_receipt_snapshot(receipts) -> list[dict]:
    return order_service._json_snapshot([{key: getattr(receipt, key) for key in ("id", "order_id", "source_saved_sheet_id", "source_ocr_result_id", "template_version_id", "payload_json", "payload_digest", "created_by", "created_at")} for receipt in receipts])



def _require_output_adoption(session, original: dict) -> None:
    from src.services.workflow_attempt_guard_service import snapshots_equal
    order = original["order"]
    order_id = order["id"]
    if not order_service._synchronous_cache_write_fence(session, order_id, original["write_input"]):
        raise ValueError("output original ownership input conflict")
    workflow = session.execute(select(OrderWorkflowState).where(OrderWorkflowState.order_id == order_id).execution_options(populate_existing=True)).scalar_one()
    if not snapshots_equal(workflow.secondary_actions_json or {}, original["write_input"]["workflow_meta"]):
        raise ValueError("output original acceptance receipt conflict")
    # Revision is claimed first; related artifact reads are locked and refreshed
    # in this same adoption transaction, never substituted as calculation input.
    artifacts = select(OrderBaggingResult).where(OrderBaggingResult.order_id == order_id).order_by(OrderBaggingResult.id)
    if session.bind.dialect.name != "sqlite":
        artifacts = artifacts.with_for_update()
    receipts = session.execute(artifacts.execution_options(populate_existing=True)).scalars().all()
    if not snapshots_equal(_bagging_receipt_snapshot(receipts), original.get("bagging_receipts")):
        raise ValueError("output original bagging receipt conflict")
    candidate = _accepted_output_candidate(order, write_session=session)
    if not snapshots_equal(candidate, original["candidate"]):
        raise ValueError("output original accepted candidate conflict")
    if not snapshots_equal(_accepted_output_origin(session, order_id, original["write_input"], candidate, lock=True), original.get("accepted_origin")):
        raise ValueError("output original acceptance lineage conflict")



def _owned_output_paths(order_id: str) -> tuple[Path, Path, Path]:
    directory = local_directory(state.OUTPUT_DIR) / uuid4().hex
    directory.mkdir(parents=True, exist_ok=False)
    return (directory / f"{order_id}_labels.csv", directory / f"{order_id}_delivery.xlsx", directory / f"{order_id}_aggregate.csv")



def _workflow_v2_lines_for_outputs(
    order: dict,
    raw_lines: object,
    *,
    require_saved_sheet: bool = False,
) -> list[dict] | None:
    order_id = str(order.get("id") or "").strip()
    if not order_id:
        if require_saved_sheet:
            raise ValueError("latest saved sheet cannot be resolved without an order id")
        return None
    try:
        with session_scope() as session:
            workflow = session.get(OrderWorkflowState, order_id)
            if workflow is None:
                if require_saved_sheet:
                    raise ValueError("latest saved sheet is missing")
                return None
            if not workflow.draft_id:
                raise ValueError("workflow-v2 saved sheet is missing")
            # A persisted draft is the canonical source even in legacy workflow states.
            draft = OrderSource.selected(order_id, workflow).draft(session)
            if draft is None:
                raise ValueError("workflow-v2 saved sheet is missing")
            workflow_template_version_id = str(getattr(workflow, "template_version_id", "") or "").strip()
            draft_template_version_id = str(getattr(draft, "template_version_id", "") or "").strip()
            if not workflow_template_version_id or not draft_template_version_id:
                raise ValueError("workflow-v2 saved sheet template version is required")
            if workflow_template_version_id != draft_template_version_id:
                raise ValueError("workflow-v2 saved sheet template does not match workflow")
            candidate = _workflow_v2_materialization_candidate(session, order, workflow, draft)
            if not isinstance(candidate, dict):
                raise ValueError("workflow-v2 saved sheet materialization is missing")
            error = str(candidate.get("error") or "").strip()
            if error:
                raise ValueError(f"workflow-v2 saved sheet materialization failed: {error}")
            lines = candidate.get("lines")
            if isinstance(lines, list) and lines:
                return [dict(line) for line in lines if isinstance(line, dict)]
            raise ValueError("workflow-v2 saved sheet produced no output lines")
    except ValueError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise ValueError(f"workflow-v2 output state lookup failed: {exc}") from exc
    return None
