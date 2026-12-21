"""Order ingestion, document selection, and version management."""

from typing import Any, Optional
from copy import deepcopy
from src.workers.ingest_mail_adapter import IngestEmailPayload
from loguru import logger
from datetime import date, datetime
from sqlalchemy import select, delete, func, update
from src.db import session_scope
from src.models.order import Order, OrderLine
from src.models.document import OrderDocument
from src.models.order_version import OrderVersion
from src.models.order_ocr_cache import OrderOcrCache
from src.models.order_ocr_evidence_run import OrderOcrEvidenceRun  # noqa: F401
from src.models.order_sheet_draft import OrderSheetDraft  # noqa: F401
from src.models.order_workflow_state import OrderWorkflowState  # noqa: F401
from src.models.order_current_state import OrderCurrentState  # noqa: F401
from src.models.ocr_job import OcrJob
from src.models.uploaded_pdf import UploadedPdf
from src.services.notification_service import record_event
from src.services import workflow_state_service
from src.services.ingest_policy import require_explicit_ingest_week
from src.services.ocr_pipeline_service import run_ocr_pipeline
from src.services.order_serialization_service import serialize_order
from src.services.workflow_attempt_guard_service import (
    lock_order_execution_input,
    capture_nonworkflow_execution,
    current_nonworkflow_execution,
    lock_nonworkflow_execution_job,
    advance_nonworkflow_order_input,
    capture_selected_pdf_receipt,
    processing_start_pdf_receipt,
    processing_start_read_input,
    _json_snapshot,
)
from .hakodate import _classify_owned_evidence_payload
from .menu_position import _apply_menu_matching
from .primitives import (
    _apply_system_managed_order_week_code,
    _format_sheet_week_label,
    _is_split_page_ingest_message,
    _make_line_id,
    _make_order_id,
    _normalize_received_at,
    _parse_date_value,
    _resolve_system_managed_order_week_code,
    _to_sheet_month_id,
)
from .repository import (
    _ensure_unique_line_ids,
    _invalidate_current_sheet_state_after_order_lines_write,
    _make_document_id,
    _make_order_version_id,
    _save_order_ocr_cache,
    persist_ocr_evidence_run,
)
from .runtime import (
    _invalidate_orders_cache,
    _update_ocr_execution_job,
    _workflow_attempt_write_fence,
    _workflow_ocr_attempt_id,
    _workflow_ocr_job_id,
)


def _run_roi_ocr_pipeline(
    *,
    job_id: str,
    pdf_bytes: bytes,
    facility_id: str | None,
    input_reference: str | None,
    preferred_template_id: str | None,
    preferred_template_ids: list[str] | None = None,
) -> str | None:
    try:
        logger.info(
            "ROI OCR pipeline start job_id={} facility_id={} template_id={} template_ids={} input_reference={}",
            job_id,
            facility_id,
            preferred_template_id,
            preferred_template_ids,
            input_reference,
        )
        output = run_ocr_pipeline(
            pdf_bytes=pdf_bytes,
            job_id=job_id,
            facility_id=facility_id,
            input_reference=input_reference,
            preferred_template_id=preferred_template_id,
            preferred_template_ids=preferred_template_ids,
            force_upload=True,
            wait_for_output=False,
        )
        output_ref = output.get("output_reference")
        logger.info(
            "ROI OCR pipeline queued job_id={} output_ref={}",
            job_id,
            output_ref,
        )
        _update_ocr_execution_job(
            job_id,
            status="running",
            template_id=output.get("template_id"),
            output_reference=output_ref,
            error_message=None,
            metrics=None,
        )
        event_type = "ocr_job_started"
        record_event(
            event_type,
            actor="system",
            target=job_id,
            fac=facility_id,
            metadata={"template_id": output.get("template_id"), "output_ref": output_ref},
        )
        return output_ref
    except Exception as exc:  # noqa: BLE001
        logger.exception(f"ROI OCR pipeline failed (job_id={job_id}): {exc}")
        _update_ocr_execution_job(job_id, status="failed", error_message=str(exc))
        record_event(
            "ocr_job_failed",
            actor="system",
            target=job_id,
            fac=facility_id,
            metadata={"error": str(exc)},
        )
        return None


def _derive_ingest_week_hint(payload: IngestEmailPayload) -> str | None:
    return require_explicit_ingest_week(payload.week_hint)


def _serialize_ingest_existing_order_preview(
    session,
    order: Order,
    *,
    match_reason: str,
    effective_week_hint: str | None,
    incoming_message_id: str | None,
    incoming_received_at,
) -> dict[str, Any]:
    current_document = None
    if str(order.current_document_id or "").strip():
        current_document = session.get(OrderDocument, order.current_document_id)
    prior_document = None
    superseded_ids = order.superseded_document_ids or []
    if superseded_ids:
        prior_document = session.get(OrderDocument, str(superseded_ids[-1] or "").strip())
    normalized_incoming_received_at = _normalize_received_at(incoming_received_at)
    normalized_week_code = _resolve_system_managed_order_week_code(order, effective_week_hint) or order.week_code
    return {
        "match_reason": match_reason,
        "order_id": order.id,
        "facility_code": order.facility_code,
        "week_code": normalized_week_code,
        "week_label": _format_sheet_week_label(normalized_week_code) or _to_sheet_month_id(normalized_week_code),
        "status": order.status,
        "line_count": len(order.lines or []),
        "current_document_id": order.current_document_id,
        "current_message_id": order.message_id,
        "superseded_document_count": len(superseded_ids),
        "existing_document": {
            "id": current_document.id if current_document else order.current_document_id,
            "storage_uri": current_document.storage_uri if current_document else order.document_uri,
            "message_id": current_document.source_email_id if current_document else order.message_id,
            "received_at": current_document.received_at.isoformat() if current_document and current_document.received_at else None,
        },
        "prior_document": {
            "id": prior_document.id,
            "storage_uri": prior_document.storage_uri,
            "message_id": prior_document.source_email_id,
            "received_at": prior_document.received_at.isoformat() if prior_document.received_at else None,
        }
        if prior_document
        else None,
        "incoming_document": {
            "message_id": str(incoming_message_id or "").strip() or None,
            "received_at": normalized_incoming_received_at.isoformat()
            if normalized_incoming_received_at is not None
            else None,
        },
        "will_supersede": True,
    }


def _find_existing_order_for_ingest(
    session,
    payload: IngestEmailPayload,
    *,
    effective_week_hint: str | None = None,
) -> tuple[Order | None, str | None, str | None]:
    normalized_week_hint = effective_week_hint if effective_week_hint is not None else _derive_ingest_week_hint(payload)
    if payload.order_id:
        explicit_order = session.get(Order, payload.order_id)
        if explicit_order is None:
            raise ValueError("ocr_order_input_missing")
        return explicit_order, "explicit_order_id", normalized_week_hint
    existing_for_message = session.execute(
        select(Order).where(Order.message_id == payload.message_id)
    ).scalar_one_or_none()
    if existing_for_message is not None:
        return existing_for_message, "message_id", normalized_week_hint
    if _is_split_page_ingest_message(payload.message_id):
        return None, None, normalized_week_hint
    if payload.facility_hint and normalized_week_hint:
        existing_for_facility_week = session.execute(
            select(Order).where(
                Order.facility_code == payload.facility_hint,
                Order.week_code == normalized_week_hint,
            )
        ).scalar_one_or_none()
        if existing_for_facility_week is not None:
            return existing_for_facility_week, "facility_week", normalized_week_hint
    return None, None, normalized_week_hint


def preview_existing_order_for_ingest(payload: IngestEmailPayload) -> dict[str, Any] | None:
    with session_scope() as session:
        existing, match_reason, effective_week_hint = _find_existing_order_for_ingest(session, payload)
        if existing is None or not match_reason:
            return None
        return _serialize_ingest_existing_order_preview(
            session,
            existing,
            match_reason=match_reason,
            effective_week_hint=effective_week_hint,
            incoming_message_id=payload.message_id,
            incoming_received_at=payload.received_at,
        )


def require_existing_ingest_selection(session, payload: IngestEmailPayload):
    from src.services.ingest_facility_selection_service import validate_selection, require_order_selection
    selection = validate_selection(payload.facility_selection, payload.facility_hint, payload.week_hint)
    existing, _, _ = _find_existing_order_for_ingest(session, payload)
    from src.services.fax_intake_page_service import protect_monthly_existing_order
    protect_monthly_existing_order(payload, existing)
    if existing is not None:
        existing = session.get(Order, existing.id, populate_existing=True, with_for_update=True)
        if existing is None:
            raise ValueError("ingest_order_selection_target_changed")
        protect_monthly_existing_order(payload, existing)
        require_order_selection(session, existing, selection)


def _snapshot_order_lines(session, order_id: str) -> list[dict[str, Any]]:
    rows = session.execute(
        select(OrderLine)
        .where(OrderLine.order_id == order_id)
        .order_by(OrderLine.date, OrderLine.daypart, OrderLine.id)
    ).scalars().all()
    return [
        {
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
        }
        for line in rows
    ]


def _next_order_version_no(session, order_id: str) -> int:
    current = session.execute(
        select(func.max(OrderVersion.version_no)).where(OrderVersion.order_id == order_id)
    ).scalar()
    return int(current or 0) + 1


def _ensure_legacy_current_order_version(session, order: Order) -> None:
    if not str(order.current_document_id or "").strip():
        return
    existing = session.execute(
        select(OrderVersion.id).where(OrderVersion.order_id == order.id).limit(1)
    ).scalar()
    if existing:
        return
    session.add(
        OrderVersion(
            id=_make_order_version_id(),
            order_id=order.id,
            version_no=1,
            document_id=order.current_document_id,
            message_id=order.message_id,
            storage_uri=order.document_uri,
            facility_code=order.facility_code,
            week_code=order.week_code,
            received_at=_normalize_received_at(order.received_at),
            line_snapshot=_snapshot_order_lines(session, order.id),
            is_current=True,
            created_at=datetime.utcnow(),
        )
    )
    session.flush()


def _record_current_order_version(session, order: Order, document: OrderDocument) -> None:
    existing = session.execute(
        select(OrderVersion).where(OrderVersion.document_id == document.id)
    ).scalars().first()
    if existing is not None:
        existing.order_id = order.id
        existing.message_id = document.source_email_id
        existing.storage_uri = document.storage_uri
        existing.facility_code = order.facility_code
        existing.week_code = order.week_code
        existing.received_at = _normalize_received_at(document.received_at)
        existing.line_snapshot = _snapshot_order_lines(session, order.id)
        existing.is_current = True
    else:
        session.execute(
            update(OrderVersion)
            .where(OrderVersion.order_id == order.id)
            .values(is_current=False)
        )
        session.add(
            OrderVersion(
                id=_make_order_version_id(),
                order_id=order.id,
                version_no=_next_order_version_no(session, order.id),
                document_id=document.id,
                message_id=document.source_email_id,
                storage_uri=document.storage_uri,
                facility_code=order.facility_code,
                week_code=order.week_code,
                received_at=_normalize_received_at(document.received_at),
                line_snapshot=_snapshot_order_lines(session, order.id),
                is_current=True,
                created_at=datetime.utcnow(),
            )
        )
    session.flush()


def _resolve_order_document_selection(
    session,
    order: Order,
    selected_document_id: str | None = None,
) -> tuple[str | None, dict[str, Any]]:
    def _received_at_value(value: Any) -> str | None:
        return value.isoformat() if hasattr(value, "isoformat") else (str(value).strip() or None if value else None)

    normalized_document_id = str(selected_document_id or "").strip()
    if normalized_document_id:
        versions = session.execute(
            select(OrderVersion).where(
                OrderVersion.order_id == order.id,
                OrderVersion.document_id == normalized_document_id,
            )
        ).scalars().all()
        if len(versions) != 1:
            return None, {"error": "document_ambiguous" if versions else "document_not_found"}
        version = versions[0]
        if not version:
            return None, {"error": "document_not_found"}
        return str(version.storage_uri or "").strip() or None, {
            "selected_document_id": str(version.document_id or "").strip() or None,
            "selected_document_version": version.version_no,
            "selected_document_is_current": bool(version.is_current),
            "selected_document_received_at": _received_at_value(version.received_at),
            "selected_version_input": deepcopy({column.key: getattr(version, column.key) for column in version.__table__.columns}),
        }
    current_versions = session.execute(
        select(OrderVersion).where(
            OrderVersion.order_id == order.id,
            OrderVersion.is_current.is_(True),
        )
    ).scalars().all()
    if len(current_versions) > 1:
        return None, {"error": "document_ambiguous"}
    current_version = current_versions[0] if current_versions else None
    if current_version:
        return str(current_version.storage_uri or "").strip() or None, {
            "selected_document_id": str(current_version.document_id or "").strip() or None,
            "selected_document_version": current_version.version_no,
            "selected_document_is_current": bool(current_version.is_current),
            "selected_document_received_at": _received_at_value(current_version.received_at),
            "selected_version_input": deepcopy({column.key: getattr(current_version, column.key) for column in current_version.__table__.columns}),
        }
    return str(order.document_uri or "").strip() or None, {
        "selected_document_id": str(order.current_document_id or "").strip() or None,
        "selected_document_version": None,
        "selected_document_is_current": True,
        "selected_document_received_at": _received_at_value(order.received_at),
    }


def _capture_nonworkflow_order_execution(job_id: str, order_id: str, selected_document_id: str | None) -> dict[str, Any]:
    with session_scope() as session:
        order = session.get(Order, order_id)
        if order is None:
            raise ValueError("order_not_found")
        input_reference, input_error = _resolve_order_document_selection(session, order, selected_document_id)
        if not input_reference:
            raise ValueError(input_error.get("error") or "ocr_input_required")
        expected_order = deepcopy({column.key: getattr(order, column.key) for column in order.__table__.columns})
    return capture_nonworkflow_execution(
        job_id, order_id=order_id, input_reference=input_reference, expected_order=expected_order,
        selected_version_input=input_error.get("selected_version_input"),
    )


def _captured_order_document_selection(session, order, selected_document_id):
    boundary = current_nonworkflow_execution()
    job_id = _workflow_ocr_job_id.get() or (boundary or {}).get("job_id")
    if not job_id or not _workflow_attempt_write_fence(session, job_id, order.id):
        return None, {"error": "selected_document_input_changed"}
    if boundary is not None:
        if boundary.get("order_id") != order.id:
            return None, {"error": "selected_document_input_changed"}
        selected = boundary.get("selected_version_input")
        uri = boundary.get("input_reference")
    else:
        job = session.get(OcrJob, job_id)
        selected = (job.metrics or {}).get("selected_version_input") if job is not None else None
        uri = job.input_reference if job is not None else None
    if boundary is not None and (boundary.get("intake_protocol") is not None or boundary.get("ingest_ocr_mode") is not None):
        if (boundary.get("intake_protocol") != "native_ingest_v2"
                or boundary.get("ingest_ocr_mode") != "hakodate"
                or _workflow_ocr_attempt_id.get() is not None or selected is not None):
            return None, {"error": "selected_document_input_changed"}
        # Native registration owns a PDF receipt, not a mutable OrderVersion snapshot.
        receipt = processing_start_pdf_receipt()
        original = processing_start_read_input()
        document = original.get("document")
        if not selected_document_id or not isinstance(receipt, dict) or not uri:
            return None, {"error": "selected_document_input_missing"}
        if (receipt.get("order_id") != order.id
                or receipt.get("document_id") != selected_document_id
                or receipt.get("storage_uri") != uri
                or order.current_document_id != selected_document_id
                or not isinstance(document, dict) or document.get("id") != selected_document_id
                or document.get("storage_uri") != uri):
            return None, {"error": "selected_document_input_changed"}
        return uri, {"selected_document_id": selected_document_id, "selected_document_version": None}
    if selected_document_id and (not selected or selected.get("document_id") != selected_document_id):
        return None, {"error": "selected_document_input_missing"}
    if selected is not None:
        return selected["storage_uri"], {
            "selected_document_id": selected["document_id"], "selected_document_version": selected["version_no"],
            "selected_document_is_current": selected["is_current"],
            "selected_document_received_at": selected["received_at"],
        }
    receipt = processing_start_pdf_receipt()
    if not isinstance(receipt, dict) or receipt.get("order_id") != order.id or not uri:
        return None, {"error": "selected_document_input_missing"}
    original = processing_start_read_input()
    document = original.get("document")
    if not isinstance(document, dict) or document.get("id") != receipt.get("document_id") or document.get("storage_uri") != uri:
        return None, {"error": "selected_document_input_changed"}
    return uri, {"selected_document_id": document["id"], "selected_document_version": None}


def _persist_ingest_pipeline_evidence(session: Any, order: Order, pipeline_result: dict[str, Any], document_status: str) -> dict[str, Any]:
    execution_input = current_nonworkflow_execution()
    if execution_input is None:
        raise ValueError("ocr_execution_input_required")
    persistable = _classify_owned_evidence_payload(pipeline_result).get("persistable")
    evidence = persist_ocr_evidence_run(
        order.id, {**pipeline_result, "first_pass_result_applied": document_status == "success"}, schema_version="v1_legacy",
        producer_version="ocr_pipeline_ingest", source="ocr-ingest-first-pass",
        status="ready" if persistable and document_status == "success" else "diagnostic_only",
        result_disposition="pipeline_result" if document_status == "success" else "rejected",
        workflow_job_id=execution_input["job_id"], refresh_workflow=False,
        write_session=session,
    )
    if not isinstance(evidence, dict) or not evidence.get("id"):
        raise ValueError("first_pass_own_evidence_persist_failed")
    return evidence


def _complete_first_pass_job_in_session(session, order, document, execution_input, evidence, *, applied):
    if not _workflow_attempt_write_fence(session, execution_input["job_id"], order.id):
        raise ValueError("ocr_execution_owner_changed")
    job = session.get(OcrJob, execution_input["job_id"])
    if job is None or not evidence.get("id"):
        raise ValueError("first_pass_own_evidence_persist_failed")
    job.status = "done" if applied else "failed"
    job.error_message = None if applied else "first_pass_output_rejected"
    job.updated_at = datetime.utcnow()
    job.metrics = {
        **(job.metrics or {}), "evidence_run_id": evidence["id"], "adopted": False,
        "processing_stage": "evidence_ready" if applied else "rejected_review_saved",
        "result_state": "evidence_ready" if applied else "review_required",
    }
    if not applied:
        from src.services.ocr_failure_diagnostics import recognition_failure_details
        job.metrics = {**job.metrics, **recognition_failure_details(evidence.get("payload_json") or {}, evidence_run_id=evidence["id"])}
    receipt = {
        "job_id": job.id, "execution_id": execution_input["execution_id"],
        "document_id": document.id, "evidence_run_id": evidence["id"],
        "status": job.status, "result_state": job.metrics["result_state"],
    }
    job.metrics = {**job.metrics, "first_pass_terminal_receipt": deepcopy(receipt)}
    from src.services.ingest_delivery_successor_service import accept
    accept(session, job, execution_input, evidence, receipt, order)
    return receipt


def _require_v1_initial_lines_owner(session, order):
    if order.lines_updated_at is None:
        raise ValueError("native_ingest_v1_initial_proof_changed")
    owners = session.execute(select(OcrJob).where(OcrJob.order_id == order.id, OcrJob.status == "done",
        OcrJob.metrics["first_pass_terminal_receipt"]["document_id"].as_string() == order.current_document_id,
        OcrJob.metrics["first_pass_terminal_receipt"]["status"].as_string() == "done",
        OcrJob.metrics["first_pass_terminal_receipt"]["result_state"].as_string() == "evidence_ready",
        OcrJob.metrics["nonworkflow_execution"]["ingest_ocr_mode"].as_string().is_(None),
        OcrJob.metrics["nonworkflow_execution"]["intake_protocol"].as_string().is_(None),
        OcrJob.metrics["nonworkflow_execution"]["ingest_lease"]["payload"]["intake_protocol"].as_string().is_(None),
        OcrJob.metrics["nonworkflow_execution"]["orders"][order.id]["order"]["lines_updated_at"].as_string()
            == _json_snapshot(order.lines_updated_at),
        OcrJob.metrics["nonworkflow_execution"]["orders"][order.id]["document"]["id"].as_string()
            == order.current_document_id).with_for_update()).scalars().all()
    if len(owners) != 1:
        raise ValueError("native_ingest_v1_initial_owner_missing" if not owners else "native_ingest_v1_initial_owner_ambiguous")
    owner = owners[0]
    metrics = owner.metrics or {}
    captured = metrics["nonworkflow_execution"]
    final = captured["orders"][order.id]
    recorded_order = final.get("order") or {}
    lease = captured.get("ingest_lease") or {}
    if not isinstance(recorded_order, dict) or not isinstance(lease, dict) or not isinstance(lease.get("payload"), dict):
        raise ValueError("native_ingest_v1_initial_proof_changed")
    receipt = metrics.get("first_pass_terminal_receipt")
    source = capture_selected_pdf_receipt(session, order)
    document = session.get(OrderDocument, order.current_document_id)
    current_lines = session.execute(select(OrderLine).where(OrderLine.order_id == order.id)
        .order_by(OrderLine.id).with_for_update()).scalars().all()
    from src.services.ingest_job_service import payload_digest
    if (captured.get("ingest_ocr_mode") is not None or captured.get("intake_protocol") is not None
            or lease.get("payload", {}).get("intake_protocol") is not None
            or metrics.get("workflow_attempt_id") is not None or owner.status != "done" or owner.error_message is not None
            or metrics.get("result_state") != "evidence_ready" or metrics.get("processing_stage") != "evidence_ready"
            or metrics.get("adopted") is not False or metrics.get("ingest_lease") != lease
            or lease.get("id") != document.source_email_id or not lease.get("input_digest")
            or payload_digest(lease.get("payload")) != lease["input_digest"]
            or captured.get("job_id") != owner.id or captured.get("order_id") != order.id
            or captured.get("job_order_id") != order.id or not captured.get("execution_id")
            or owner.input_reference != source["storage_uri"] or captured.get("input_reference") != source["storage_uri"]
            or captured.get("selected_pdf_receipt") != source
            or not isinstance(receipt, dict)
            or receipt != {"job_id": owner.id, "execution_id": captured["execution_id"], "document_id": document.id,
                "evidence_run_id": metrics.get("evidence_run_id"), "status": "done", "result_state": "evidence_ready"}
            or any(metrics.get(key) is not None for key in ("non_ocr_terminal_receipt", "rerun_terminal_receipt", "source_failure_receipt"))
            or any(recorded_order.get(key) != _json_snapshot(getattr(order, key)) for key in
                ("id", "current_document_id", "document_uri", "message_id", "facility_code", "week_code",
                 "template_version_id", "received_at", "lines_updated_at"))
            or (final.get("document") or {}).get("status") != "success"
            or any((final.get("document") or {}).get(key) != _json_snapshot(getattr(document, key)) for key in
                ("id", "facility_code", "week_code", "storage_uri", "source_email_id", "received_at"))
            or final.get("lines") != _json_snapshot([
                {column.key: getattr(line, column.key) for column in line.__table__.columns} for line in current_lines])):
        raise ValueError("native_ingest_v1_initial_proof_changed")
    evidence = session.get(OrderOcrEvidenceRun, receipt["evidence_run_id"])
    execution = evidence.payload_json.get("_ocr_execution") if evidence is not None and isinstance(evidence.payload_json, dict) else None
    if (evidence is None or evidence.order_id != order.id or evidence.template_version_id != order.template_version_id
            or evidence.producer_version != "ocr_pipeline_ingest" or evidence.status != "ready"
            or not isinstance(execution, dict) or execution.get("job_id") != owner.id
            or execution.get("nonworkflow_execution_id") != captured["execution_id"]
            or execution.get("workflow_attempt_id") is not None or execution.get("evidence_run_id") != evidence.id
            or execution.get("selected_pdf_receipt") != source):
        raise ValueError("native_ingest_v1_initial_evidence_changed")
    from src.services.workflow_attempt_guard_service import verify_selected_pdf_receipt
    if not verify_selected_pdf_receipt(session, source):
        raise ValueError("native_ingest_v1_initial_source_changed")


def _require_native_initial_lines_replaceable(session, order):
    row = session.get(OrderWorkflowState, order.id)
    meta = ((row.secondary_actions_json or {}).get("workflow_v2") or {}) if row is not None else {}
    if (order.status == "確定" or (row is not None and (row.evidence_run_id or row.draft_id or row.confirmed_snapshot_id))
            or session.query(OrderSheetDraft.id).filter(OrderSheetDraft.order_id == order.id).first() is not None):
        raise ValueError("native_ingest_operator_state_in_use")
    cache = session.get(OrderOcrCache, order.id)
    if cache is not None and isinstance((cache.payload or {}).get("_edited_ocr"), dict):
        raise ValueError("native_ingest_operator_state_in_use")
    lines = _snapshot_order_lines(session, order.id)
    recorded = meta.get("initial_lines_receipt")
    if any(line["quantity_corrected"] is not None for line in lines):
        raise ValueError("native_ingest_operator_lines_in_use")
    if lines:
        if recorded is None:
            _require_v1_initial_lines_owner(session, order)
        elif (not isinstance(recorded, dict) or recorded.get("document_id") != order.current_document_id
                or recorded.get("lines") != lines or recorded.get("lines_updated_at") != _json_snapshot(order.lines_updated_at)):
            raise ValueError("native_ingest_operator_lines_in_use")
    return lines


def create_order_from_ingest(
    payload: IngestEmailPayload,
    lines: Optional[list[dict]] = None,
    ocr_attempts: int = 1,
    document_status: str = "success",
    error_message: Optional[str] = None,
    execution_input: dict[str, Any] | None = None,
    pipeline_result: dict[str, Any] | None = None,
    registration_job_id: str | None = None,
    save_result_cache: bool = False,
    mapping_policy: dict[str, Any] | None = None,
):
    require_explicit_ingest_week(payload.week_hint)
    from src.services.ingest_facility_selection_service import (
        validate_selection, require_order_selection, materialize_selection,
    )
    selection = validate_selection(payload.facility_selection, payload.facility_hint, payload.week_hint)
    if lines is not None and not isinstance(mapping_policy, dict):
        raise ValueError("first_pass_mapping_policy_missing")
    if lines is not None and (
        not isinstance(pipeline_result, dict)
        or (pipeline_result.get("_first_pass_recognizer") or {}).get("mapped_lines") != [
            {key: value.isoformat() if isinstance(value, (datetime, date)) else value for key, value in line.items()}
            for line in lines
        ]
    ):
        raise ValueError("first_pass_recognizer_lines_mismatch")
    if isinstance(pipeline_result, dict) and lines is None and document_status == "success":
        document_status = "error"
        error_message = error_message or "first_pass_output_not_applied"
    with session_scope() as session:
        received_at = _normalize_received_at(payload.received_at)
        from src.services.ingest_job_service import current_ingest_lease, lock_ingest_lease
        ingest_lease = execution_input.get("ingest_lease") if execution_input is not None else current_ingest_lease()
        if ingest_lease is not None and not lock_ingest_lease(session, ingest_lease):
            raise ValueError("ingest_attempt_changed")
        if ingest_lease is None or (ingest_lease.get("payload") or {}).get("facility_selection") != selection:
            raise ValueError("ingest_facility_selection_owner_changed")
        effective_week_hint = _derive_ingest_week_hint(payload)
        if execution_input is None and lines is None:
            # Serialize the existing registration keys before a new parent exists.
            keys = ["ingest-message:" + payload.message_id]
            if payload.facility_hint and effective_week_hint and not _is_split_page_ingest_message(payload.message_id):
                keys.append("ingest-facility-week:" + payload.facility_hint + ":" + effective_week_hint)
            if session.bind.dialect.name == "postgresql":
                for key in sorted(keys):
                    session.execute(select(func.pg_advisory_xact_lock(func.hashtextextended(key, 0))))
            elif session.bind.dialect.name == "sqlite":
                if payload.uploaded_pdf_id:
                    claim = session.execute(update(UploadedPdf).where(UploadedPdf.id == payload.uploaded_pdf_id).values(message_id=UploadedPdf.message_id))
                elif registration_job_id:
                    claim = session.execute(update(OcrJob).where(OcrJob.id == registration_job_id).values(status=OcrJob.status))
                else:
                    raise ValueError("ingest_registration_source_required")
                if claim.rowcount != 1:
                    raise ValueError("ingest_registration_source_missing")
        existing, match_reason, effective_week_hint = _find_existing_order_for_ingest(
            session, payload, effective_week_hint=effective_week_hint,
        )
        from src.services.fax_intake_page_service import protect_monthly_existing_order
        protect_monthly_existing_order(payload, existing)
        if existing is not None:
            if ':period:' in payload.message_id:
                existing = session.get(Order, existing.id, populate_existing=True, with_for_update=True)
                if existing is None:
                    raise ValueError('ingest_registered_order_changed')
                protect_monthly_existing_order(payload, existing)
            require_order_selection(session, existing, selection)
            selected_projection_id = existing.template_version_id
        else:
            if execution_input is not None:
                raise ValueError("ingest_registered_order_missing")
            selected_projection_id = materialize_selection(session, selection)
        if ingest_lease is not None and payload.order_id is not None and (existing is None or existing.id != payload.order_id):
            raise ValueError("ingest_registered_order_changed")
        if execution_input is None and existing is not None:
            if lock_order_execution_input(session, existing.id) is None:
                raise ValueError("ocr_order_input_missing")
        if lines is not None and execution_input is None:
            raise ValueError("ocr_execution_input_required")
        if lines is not None and not isinstance(pipeline_result, dict):
            raise ValueError("first_pass_pipeline_result_missing")
        if execution_input is not None:
            if current_nonworkflow_execution() is not execution_input:
                raise ValueError("ocr_execution_input_required")
            target = existing
            if target is not None:
                if not _workflow_attempt_write_fence(session, execution_input["job_id"], target.id):
                    raise ValueError("ocr_execution_owner_changed")
            elif execution_input.get("order_id") is not None or not lock_nonworkflow_execution_job(session, execution_input):
                raise ValueError("ocr_execution_owner_changed")
        existing_document = (
            session.execute(
                select(OrderDocument)
                .where(OrderDocument.source_email_id == payload.message_id)
                .order_by(OrderDocument.received_at.desc(), OrderDocument.id.desc())
            )
            .scalars()
            .first()
        )
        continuation_document = None
        if ingest_lease is not None and payload.order_document_id is not None and (existing_document is None or existing_document.id != payload.order_document_id):
            raise ValueError("ingest_registered_source_changed")
        terminal_without_result = execution_input is not None and pipeline_result is None and document_status in {"skipped", "error"}
        if terminal_without_result and lines is not None:
            raise ValueError("non_ocr_terminal_result_invalid")
        if existing_document is not None and execution_input is not None and (isinstance(pipeline_result, dict) or terminal_without_result):
            captured_document = execution_input["orders"][existing.id].get("document") if existing is not None else None
            if (
                existing is None or not isinstance(captured_document, dict)
                or captured_document.get("id") != existing_document.id
                or existing.current_document_id != existing_document.id
                or captured_document.get("storage_uri") != payload.pdf_uri
                or captured_document.get("source_email_id") != payload.message_id
            ):
                raise ValueError("first_pass_registered_input_changed")
            if captured_document.get("status") != "processing":
                raise ValueError("first_pass_document_already_completed")
            continuation_document = existing_document
        if existing_document is not None and continuation_document is None:
            existing_order = existing
            if existing_order is not None:
                historical_document_ids = {
                    str(document_id or "").strip()
                    for document_id in (existing_order.superseded_document_ids or [])
                    if str(document_id or "").strip()
                }
                current_document_id = str(existing_order.current_document_id or "").strip()
                if existing_document.id == current_document_id or existing_document.id in historical_document_ids:
                    needs_context_update = (
                        (not str(existing_order.week_code or "").strip() and str(effective_week_hint or "").strip())
                        or (not str(existing_order.facility_code or "").strip() and str(payload.facility_hint or "").strip())
                    )
                    if needs_context_update:
                        pass
                    else:
                        if ingest_lease is not None and execution_input is None:
                            if existing_document.id != current_document_id or existing_document.storage_uri != payload.pdf_uri:
                                raise ValueError("ingest_registered_source_changed")
                            existing_document.status = "processing"
                            existing_document.error_message = "ocr_pending"
                        _ensure_legacy_current_order_version(session, existing_order)
                        if existing_document.id == current_document_id:
                            _record_current_order_version(session, existing_order, existing_document)
                        if execution_input is not None:
                            advance_nonworkflow_order_input(session, execution_input, existing_order)
                        serialized = serialize_order(existing_order, allow_unresolved_menu_amount=True)
                        serialized["ingest_registration_receipt"] = {"order_id": existing_order.id, "document_id": existing_document.id}
                        if isinstance(pipeline_result, dict):
                            serialized["first_pass_evidence"] = _persist_ingest_pipeline_evidence(
                                session, existing_order, pipeline_result, document_status,
                            )
                        return serialized
        doc_id = continuation_document.id if continuation_document is not None else _make_document_id()
        document = continuation_document if continuation_document is not None else OrderDocument(
            id=doc_id,
            facility_code=payload.facility_hint,
            week_code=effective_week_hint,
            storage_uri=payload.pdf_uri,
            source_email_id=payload.message_id,
            received_at=received_at,
            ocr_attempts=ocr_attempts,
            status=document_status,
            error_message=error_message,
        )
        if continuation_document is not None:
            document.ocr_attempts = ocr_attempts
            document.status = document_status
            document.error_message = error_message
            order = existing
            if not terminal_without_result:
                order.facility_code = payload.facility_hint
                _apply_system_managed_order_week_code(order, effective_week_hint)
        else:
            from src.services.ingest_delivery_successor_service import insert_before_dependents
            insert_before_dependents(session, document)
        if existing and continuation_document is None:
            order = existing
            native_transition = None
            if payload.intake_protocol == "native_ingest_v2" and not payload.skip_ocr and execution_input is None:
                _require_native_initial_lines_replaceable(session, order)
                previous_document = session.get(OrderDocument, order.current_document_id)
                if previous_document is None or registration_job_id is None:
                    raise ValueError("native_ingest_previous_source_required")
                previous_source = capture_selected_pdf_receipt(session, order)
                _record_current_order_version(session, order, previous_document)
                previous_version = session.query(OrderVersion).filter_by(document_id=previous_document.id).one()
                native_transition = {"order_id": order.id, "old_source": previous_source,
                    "old_version": _json_snapshot({column.key: getattr(previous_version, column.key) for column in previous_version.__table__.columns}),
                    "new_document_id": doc_id, "new_message_id": payload.message_id,
                    "new_storage_uri": payload.pdf_uri, "new_sha256": payload.content_sha256,
                    "business_generation": ingest_lease["generation"]}
                session.execute(delete(OrderLine).where(OrderLine.order_id == order.id))
            _ensure_legacy_current_order_version(session, order)
            if order.current_document_id:
                prior = order.superseded_document_ids or []
                order.superseded_document_ids = prior + [order.current_document_id]
            order.facility_code = payload.facility_hint
            _apply_system_managed_order_week_code(order, effective_week_hint)
            order.document_uri = payload.pdf_uri
            order.message_id = payload.message_id
            order.received_at = received_at
            order.status = "要確認"
            order.current_document_id = doc_id
            order.archived_at = None
            order.archived_by = None
            if native_transition is not None:
                prepared = session.get(OcrJob, registration_job_id)
                if prepared is None or (prepared.metrics or {}).get("ingest_lease") != ingest_lease:
                    raise ValueError("native_ingest_registration_owner_changed")
                prepared.metrics = {**prepared.metrics, "ingest_document_transition": native_transition}
            logger.info("Order superseded and updated", order_id=order.id, match_reason=match_reason)
        elif existing is None:
            order = Order(
                id=_make_order_id(),
                template_version_id=selected_projection_id,
                facility_code=payload.facility_hint,
                week_code=effective_week_hint,
                document_uri=payload.pdf_uri,
                message_id=payload.message_id,
                received_at=received_at,
                status="要確認",
                current_document_id=doc_id,
            )
            session.add(order)
            if execution_input is not None:
                execution_input.setdefault("created_order_ids", []).append(order.id)
            logger.info("Order created", order_id=order.id)
        session.flush()
        if lines is not None:
            policy = mapping_policy
            min_ratio = float(policy.get("menu_match_min_ratio", 0.72))
            week_id = effective_week_hint
            if week_id:
                lines = _apply_menu_matching(lines, week_id, payload.facility_hint, min_ratio, session=session)
            lines = _ensure_unique_line_ids(lines)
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
        session.flush()
        _record_current_order_version(session, order, document)
        session.refresh(order)
        if execution_input is not None:
            advance_nonworkflow_order_input(session, execution_input, order)
            current_state = session.get(OrderCurrentState, order.id)
            if current_state is not None:
                session.delete(current_state)
        serialized = serialize_order(order, allow_unresolved_menu_amount=True)
        serialized["ingest_registration_receipt"] = {"order_id": order.id, "document_id": document.id}
        serialized["first_pass_result_applied"] = lines is not None and document_status == "success"
        if terminal_without_result:
            job = session.get(OcrJob, execution_input["job_id"])
            if job is None:
                raise ValueError("ocr_execution_owner_changed")
            skipped = document_status == "skipped"
            job.status = "done" if skipped else "failed"
            job.error_message = None if skipped else error_message
            job.updated_at = datetime.utcnow()
            job.metrics = {
                **(job.metrics or {}), "processing_stage": "registration_skipped" if skipped else "hard_failed",
                "result_state": "skipped" if skipped else "hard_failed", "adopted": False,
                "skip_reason": error_message if skipped else None,
            }
            serialized["non_ocr_terminal_receipt"] = {
                "job_id": job.id, "execution_id": execution_input["execution_id"],
                "document_id": document.id, "status": job.status,
                "result_state": "skipped" if skipped else "hard_failed",
            }
            job.metrics = {**job.metrics,
                "non_ocr_terminal_receipt": deepcopy(serialized["non_ocr_terminal_receipt"])}
        if isinstance(pipeline_result, dict):
            serialized["first_pass_evidence"] = _persist_ingest_pipeline_evidence(
                session, order, pipeline_result, document_status,
            )
            evidence = serialized["first_pass_evidence"]
            applied = serialized["first_pass_result_applied"] and evidence.get("selectable") is True
            if save_result_cache and applied:
                cache_result = _save_order_ocr_cache(
                    order.id, {**pipeline_result, "_ocr_execution": deepcopy(evidence["payload_json"]["_ocr_execution"])},
                    job_id=execution_input["job_id"], persist_evidence=False,
                    refresh_workflow=False, write_session=session,
                )
                if cache_result is None:
                    raise ValueError("first_pass_cache_persist_failed")
            serialized["first_pass_terminal_receipt"] = _complete_first_pass_job_in_session(
                session, order, document, execution_input, evidence, applied=applied,
            )
    _invalidate_orders_cache()
    if execution_input is None:
        _invalidate_current_sheet_state_after_order_lines_write(serialized["id"])
    try:
        workflow_state_service.refresh_workflow_state(serialized["id"])
    except Exception as exc:  # noqa: BLE001
        logger.warning("Workflow state refresh failed after ingest create", order_id=serialized.get("id"), error=str(exc))
    return serialized
