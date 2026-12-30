"""Order listings, persistence, archival, and OCR caches."""

from typing import Any, Optional
from contextlib import nullcontext
from copy import deepcopy
import json
import hashlib
import time
from loguru import logger
from uuid import uuid4
from datetime import date, datetime
from sqlalchemy import select, delete, func, or_
from src.db import session_scope, current_database_uri
from src.models.order import Order, OrderLine, OrderMenuSnapshot
from src.models.document import OrderDocument
from src.models.order_version import OrderVersion
from src.models.order_ocr_cache import OrderOcrCache
from src.models.order_ocr_revision import OrderOcrRevision  # noqa: F401
from src.models.order_ocr_evidence_run import OrderOcrEvidenceRun  # noqa: F401
from src.models.order_sheet_draft import OrderSheetDraft  # noqa: F401
from src.models.order_sheet_patch_candidate import OrderSheetPatchCandidate  # noqa: F401
from src.models.order_workflow_state import OrderWorkflowState  # noqa: F401
from src.models.order_current_state import OrderCurrentState  # noqa: F401
from src.models.order_critical_decision import OrderCriticalDecision  # noqa: F401
from src.models.order_confirmed_snapshot import OrderConfirmedSnapshot  # noqa: F401
from src.models.ocr_job import OcrJob
from src.models.output import (
    Bag,
    LabelRow,
    DeliveryNote,
    ManufacturingAggregateRow,
    DailyOutputPortionOverride,
)
from src.models.ingest_job import IngestJob  # noqa: F401
from src.models.uploaded_pdf import UploadedPdf, UploadedPdfAttempt  # noqa: F401
from src.models.facility import FacilityConfig
from src.services.notification_service import record_event
from src.services.order_list_contract import (
    normalize_limit as _normalize_order_list_limit,
    parse_cursor_received_at as _parse_order_list_cursor_received_at,
    normalize_cursor_id as _normalize_order_list_cursor_id,
)
from src.services import config_service, menu_service
from src.services import (
    evidence_manifest_service,
    ocr_evidence_service,
    order_current_state_service,
)
from src.services import workflow_state_service
from src.services.ocr_job_service import (
    get_recorded_order_job_bindings,
    recorded_order_job_fields,
)
from src.services.order_serialization_service import (
    serialize_order,
    serialize_order_summary,
)
from src.services.workflow_attempt_guard_service import (
    lock_actual_write_ownership,
    current_nonworkflow_execution,
    advance_nonworkflow_order_input,
    processing_start_pdf_receipt,
    processing_start_configured_input,
)
from .hakodate import (
    _augment_hakodate_ocr_payload_artifacts,
    _hakodate_owned_source,
    _payload_has_hakodate_output_content,
    _validate_hakodate_owned_artifacts,
)
from .menu_position import LegacyOcrEvidenceFallbackDisabledError, _collect_menu_items_for_week
from .order_config import _resolve_order_current_week_selection
from .pipeline_payload import _annotate_payload_with_template_field_schema
from .primitives import (
    _format_sheet_week_label,
    _is_blank_menu_value,
    _make_line_id,
    _normalize_sheet_week_value,
    _parse_date_value,
    _to_sheet_month_id,
)
from .revisions import _lines_timestamp_conflict_detail
from .runtime import (
    _invalidate_orders_cache,
    _orders_cache,
    _orders_cache_lock,
    _synchronous_cache_write_fence,
    _workflow_attempt_write_fence,
    _workflow_ocr_attempt_id,
    _workflow_ocr_revision,
)


def clear_all():
    with session_scope() as session:
        session.execute(delete(DailyOutputPortionOverride))
        session.execute(delete(LabelRow))
        session.execute(delete(Bag))
        session.execute(delete(DeliveryNote))
        session.execute(delete(ManufacturingAggregateRow))
        session.execute(delete(FacilityConfig))
        session.execute(delete(OrderCriticalDecision))
        session.execute(delete(OrderCurrentState))
        session.execute(delete(OrderWorkflowState))
        session.execute(delete(OrderConfirmedSnapshot))
        session.execute(delete(OrderSheetDraft))
        session.execute(delete(OrderSheetPatchCandidate))
        session.execute(delete(OrderOcrEvidenceRun))
        session.execute(delete(OrderOcrRevision))
        session.execute(delete(OrderOcrCache))
        session.execute(delete(OrderVersion))
        session.execute(delete(OrderDocument))
        session.execute(delete(OrderLine))
        session.execute(delete(OrderMenuSnapshot))
        session.execute(delete(Order))
        session.execute(delete(IngestJob))
        session.execute(delete(UploadedPdfAttempt))
        session.execute(delete(UploadedPdf))
    _invalidate_orders_cache()


def delete_orders_by_message_prefix(prefix: str) -> int:
    if not prefix:
        return 0
    removed = 0
    with session_scope() as session:
        orders = (
            session.execute(select(Order).where(Order.message_id.like(f"{prefix}%")))
            .scalars()
            .all()
        )
        for order in orders:
            session.execute(delete(LabelRow).where(LabelRow.order_id == order.id))
            session.execute(delete(Bag).where(Bag.order_id == order.id))
            session.execute(delete(DeliveryNote).where(DeliveryNote.order_id == order.id))
            session.execute(delete(OrderCriticalDecision).where(OrderCriticalDecision.order_id == order.id))
            session.execute(delete(OrderCurrentState).where(OrderCurrentState.order_id == order.id))
            session.execute(delete(OrderWorkflowState).where(OrderWorkflowState.order_id == order.id))
            session.execute(delete(OrderConfirmedSnapshot).where(OrderConfirmedSnapshot.order_id == order.id))
            session.execute(delete(OrderSheetDraft).where(OrderSheetDraft.order_id == order.id))
            session.execute(delete(OrderSheetPatchCandidate).where(OrderSheetPatchCandidate.order_id == order.id))
            session.execute(delete(OrderOcrEvidenceRun).where(OrderOcrEvidenceRun.order_id == order.id))
            session.execute(delete(OrderOcrRevision).where(OrderOcrRevision.order_id == order.id))
            session.execute(delete(OrderOcrCache).where(OrderOcrCache.order_id == order.id))
            session.execute(delete(OrderVersion).where(OrderVersion.order_id == order.id))
            session.execute(delete(OrderDocument).where(OrderDocument.order_id == order.id))
            session.execute(delete(OrderMenuSnapshot).where(OrderMenuSnapshot.order_id == order.id))
            session.execute(delete(OrderLine).where(OrderLine.order_id == order.id))
            session.execute(delete(Order).where(Order.id == order.id))
            removed += 1
        if removed:
            session.execute(delete(IngestJob).where(IngestJob.id.like(f"{prefix}%")))
            session.execute(delete(UploadedPdfAttempt).where(UploadedPdfAttempt.uploaded_pdf_id.in_(
                select(UploadedPdf.id).where(UploadedPdf.message_id.like(f"{prefix}%"))
            )))
            session.execute(delete(UploadedPdf).where(UploadedPdf.message_id.like(f"{prefix}%")))
    if removed:
        _invalidate_orders_cache()
    return removed


def find_order_by_message_id(message_id: str) -> dict | None:
    token = str(message_id or "").strip()
    if not token:
        return None
    with session_scope() as session:
        order = (
            session.execute(
                select(Order)
                .where(Order.message_id == token)
                .order_by(Order.received_at.desc(), Order.id.desc())
            )
            .scalars()
            .first()
        )
        if not order:
            return None
        return {
            "id": order.id,
            "message_id": order.message_id,
            "facility_id": order.facility_code,
            "week_id": order.week_code,
            "status": order.status,
            "received_at": order.received_at.isoformat() if order.received_at else None,
        }


def _make_document_id() -> str:
    return f"DOC{uuid4().hex[:8]}"


def _make_order_version_id() -> str:
    return f"ORV{uuid4().hex[:8]}"


def _existing_line_ids(candidate_ids: set[str], *, exclude_order_id: str | None = None) -> set[str]:
    normalized = {str(item or "").strip() for item in candidate_ids if str(item or "").strip()}
    if not normalized:
        return set()
    with session_scope() as session:
        query = select(OrderLine.id).where(OrderLine.id.in_(normalized))
        if exclude_order_id:
            query = query.where(OrderLine.order_id != exclude_order_id)
        rows = session.execute(query).scalars().all()
    return {str(item or "").strip() for item in rows if str(item or "").strip()}


def _ensure_unique_line_ids(
    lines: list[dict] | None,
    *,
    exclude_order_id: str | None = None,
) -> list[dict]:
    if not isinstance(lines, list):
        return []
    initial_candidates = {
        str(raw.get("id") or "").strip()
        for raw in lines
        if isinstance(raw, dict) and str(raw.get("id") or "").strip()
    }
    existing_ids = _existing_line_ids(initial_candidates, exclude_order_id=exclude_order_id)
    normalized: list[dict] = []
    used_ids: set[str] = set()
    for raw in lines:
        if not isinstance(raw, dict):
            continue
        line = dict(raw)
        candidate = str(line.get("id") or "").strip()
        if not candidate or candidate in used_ids or candidate in existing_ids:
            candidate = _make_line_id()
            while candidate in used_ids or candidate in existing_ids:
                candidate = _make_line_id()
            line["id"] = candidate
        else:
            line["id"] = candidate
        used_ids.add(candidate)
        normalized.append(line)
    return normalized


def _line_digest(rows: list[dict]) -> str:
    normalized = []
    for row in rows:
        normalized.append(
            {
                "date": str(row.get("date") or ""),
                "daypart": row.get("daypart") or "",
                "menu_name": row.get("menu_name") or "",
                "diet_type": row.get("diet_type") or "",
                "area_id": row.get("area_id") or "",
                "bag_type": row.get("bag_type") or "",
                "quantity_original": row.get("quantity_original"),
                "quantity_corrected": row.get("quantity_corrected"),
                "change_note": row.get("change_note") or "",
            }
        )
    normalized.sort(
        key=lambda item: (
            item["date"],
            item["menu_name"],
            item["diet_type"],
            item["area_id"],
            item["bag_type"],
            str(item["quantity_original"]),
            str(item["quantity_corrected"]),
            item["change_note"],
        )
    )
    payload = json.dumps(normalized, ensure_ascii=True, sort_keys=True)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _orders_cache_key(status, include_archived, limit):
    return (current_database_uri(), status, bool(include_archived), limit)


def _store_orders_cache(key, orders):
    now = time.monotonic()
    with _orders_cache_lock:
        for expired in [name for name, (created, _) in _orders_cache.items() if now - created >= 30]:
            del _orders_cache[expired]
        _orders_cache.pop(key, None)
        _orders_cache[key] = (now, deepcopy(orders))
        while len(_orders_cache) > 32:
            del _orders_cache[next(iter(_orders_cache))]


def _invalidate_current_sheet_state_after_order_lines_write(order_id: str) -> None:
    normalized_order_id = str(order_id or "").strip()
    if not normalized_order_id:
        return
    order_current_state_service.delete_current_state(normalized_order_id)


def get_order_dashboard() -> dict[str, Any]:
    """Stored order facts only; execution eligibility remains in guarded reads."""
    from src.services.order_overview_read import unresolved_upload_conditions
    counts = {key: 0 for key in ("未着", "要確認", "確定", "エラー")}
    stats = {"counts": counts, "unresolved": 0, "latestReceived": None, "total": 0}
    weeks: dict[str, dict] = {}
    week_ids: set[str] = set()

    def accumulate(facility, week_code, status, count, received_at):
        week = _to_sheet_month_id(week_code)
        if week:
            week_ids.add(week)
        label = week or "未確定"
        row = weeks.setdefault(label, {"week": label, "counts": dict.fromkeys(counts, 0), "unresolved": 0})
        stats["total"] += count
        if status in counts:
            counts[status] += count
            row["counts"][status] += count
        if not facility:
            stats["unresolved"] += count
            row["unresolved"] += count
        if received_at is not None and (stats["latestReceived"] is None or received_at > stats["latestReceived"]):
            stats["latestReceived"] = received_at

    with session_scope() as session:
        from src.models.dashboard_counts_v1 import DashboardCount
        for facility, week, status, count in session.execute(select(
            DashboardCount.facility, DashboardCount.week, DashboardCount.status, DashboardCount.row_count,
        )):
            accumulate(facility, week, status, count, None)
        pending = [dict(row) for row in session.execute(select(
            Order.id, Order.facility_code.label("facility"), Order.week_code.label("week"),
            Order.status, Order.received_at,
        ).where(or_(Order.status == "要確認", Order.facility_code.is_(None), Order.facility_code == ""))
            .order_by(Order.received_at.desc().nullslast(), Order.id.desc()).limit(8)).mappings()]
        visible_upload = unresolved_upload_conditions()
        latest_order = session.execute(select(Order.received_at).order_by(Order.received_at.desc()).limit(1)).scalar_one_or_none()
        latest_upload = session.execute(select(UploadedPdf.received_at).where(*visible_upload)
            .order_by(UploadedPdf.received_at.desc()).limit(1)).scalar_one_or_none()
        stats["latestReceived"] = max((value for value in (latest_order, latest_upload) if value is not None), default=None)
        uploads = session.execute(select(
            UploadedPdf.id, UploadedPdf.facility_hint, UploadedPdf.week_hint, UploadedPdf.received_at,
        ).where(*visible_upload, or_(UploadedPdf.facility_hint.is_(None), UploadedPdf.facility_hint == ""))
            .order_by(UploadedPdf.received_at.desc().nullslast(), UploadedPdf.id.desc()).limit(8)).mappings()
        for upload in uploads:
            pending.append({"id": f"UPLOAD-{upload['id']}", "facility": upload["facility_hint"],
                            "source_kind": "uploaded_pdf", "uploaded_pdf_id": upload["id"],
                            "week": upload["week_hint"], "status": "アップロード済み", "received_at": upload["received_at"]})
        pending.sort(key=_order_list_sort_key, reverse=True)
        pending = [{**row, "week": _to_sheet_month_id(row["week"])} for row in pending[:8]]
    return {"stats": stats, "weeks": [weeks[key] for key in sorted(weeks)], "week_ids": sorted(week_ids), "pending_orders": pending}


def _fetch_orders(
    status: Optional[str],
    *,
    include_archived: bool = True,
    limit: int | None = None,
    before_received_at: str | None = None,
    before_id: str | None = None,
    job_bindings_out: dict[str, dict[str, Any]] | None = None,
    only_unassigned: bool = False,
    include_job_bindings: bool = True,
) -> list[dict]:
    normalized_limit = _normalize_order_list_limit(limit)
    cursor_received_at = _parse_order_list_cursor_received_at(before_received_at)
    cursor_id = _normalize_order_list_cursor_id(before_id)
    with session_scope() as session:
        query = select(
            Order.id,
            Order.facility_code,
            Order.week_code,
            Order.status,
            Order.document_uri,
            Order.message_id,
            Order.received_at,
            Order.current_document_id,
            Order.superseded_document_ids,
            Order.lines_updated_at,
            Order.archived_at,
            Order.archived_by,
        )
        if status:
            query = query.where(Order.status == status)
        if not include_archived:
            query = query.where(Order.archived_at.is_(None))
        if only_unassigned:
            unresolved_weeks = [value for value in session.scalars(select(Order.week_code).distinct())
                                if not _to_sheet_month_id(value)]
            query = query.where(or_(Order.facility_code.is_(None), Order.facility_code == "",
                                    Order.week_code.is_(None), Order.week_code.in_(unresolved_weeks)))
        if cursor_received_at is not None:
            if cursor_id:
                query = query.where(
                    or_(
                        Order.received_at < cursor_received_at,
                        (Order.received_at == cursor_received_at) & (Order.id < cursor_id),
                    )
                )
            else:
                query = query.where(Order.received_at < cursor_received_at)
        query = query.order_by(Order.received_at.desc(), Order.id.desc())
        if normalized_limit is not None:
            query = query.limit(normalized_limit)
        rows = session.execute(query).mappings().all()
        payloads: list[dict[str, Any]] = []
        for row in rows:
            week_code = row["week_code"]
            week_month_id = _to_sheet_month_id(week_code)
            week_value = _normalize_sheet_week_value(week_code) or week_month_id
            week_label = _format_sheet_week_label(week_code) or week_month_id
            archived_at = row["archived_at"]
            payloads.append(
                {
                    "id": row["id"],
                    "facility": row["facility_code"],
                    "week": week_month_id,
                    "week_value": week_value,
                    "week_label": week_label,
                    "status": row["status"],
                    "document": row["document_uri"],
                    "message_id": row["message_id"],
                    "received_at": row["received_at"],
                    "document_id": row["current_document_id"],
                    "superseded_document_ids": row["superseded_document_ids"] or [],
                    "lines_updated_at": row["lines_updated_at"],
                    "archived_at": archived_at,
                    "archived_by": row["archived_by"],
                    "is_archived": bool(archived_at),
                }
            )
        if not status or status == "アップロード済み":
            upload_query = select(
                UploadedPdf.id,
                UploadedPdf.message_id,
                UploadedPdf.original_filename,
                UploadedPdf.storage_uri,
                UploadedPdf.received_at,
                UploadedPdf.facility_hint,
                UploadedPdf.week_hint,
                UploadedPdf.facility_name,
                UploadedPdf.status,
                UploadedPdf.current_stage,
                UploadedPdf.current_order_id,
                UploadedPdf.current_document_id,
                UploadedPdf.last_error_code,
                UploadedPdf.last_error_message,
            ).where(UploadedPdf.current_order_id.is_(None)).where(or_(
                func.lower(func.trim(func.coalesce(UploadedPdf.status, ""))) != "completed",
                UploadedPdf.current_document_id.is_(None), UploadedPdf.current_document_id == "",
            ))
            if only_unassigned:
                unresolved_weeks = [value for value in session.scalars(select(UploadedPdf.week_hint).distinct())
                                    if not _to_sheet_month_id(value)]
                upload_query = upload_query.where(or_(UploadedPdf.facility_hint.is_(None), UploadedPdf.facility_hint == "",
                    UploadedPdf.week_hint.is_(None), UploadedPdf.week_hint.in_(unresolved_weeks)))
            if cursor_received_at is not None:
                if cursor_id:
                    upload_cursor_id = cursor_id.removeprefix("UPLOAD-")
                    upload_query = upload_query.where(
                        or_(
                            UploadedPdf.received_at < cursor_received_at,
                            (UploadedPdf.received_at == cursor_received_at) & (UploadedPdf.id < upload_cursor_id),
                        )
                    )
                else:
                    upload_query = upload_query.where(UploadedPdf.received_at < cursor_received_at)
            uploaded_rows = (
                session.execute(
                    upload_query.order_by(UploadedPdf.received_at.desc(), UploadedPdf.id.desc()).limit(
                        min(200, normalized_limit) if normalized_limit is not None else 200
                    )
                )
                .mappings()
                .all()
            )
            for upload in uploaded_rows:
                upload_status = str(upload["status"] or "").strip().lower()
                if upload_status == "completed" and upload["current_document_id"]:
                    continue
                week_hint = str(upload["week_hint"] or "").strip()
                week_month_id = _to_sheet_month_id(week_hint)
                week_value = _normalize_sheet_week_value(week_hint) or week_month_id or week_hint
                week_label = _format_sheet_week_label(week_hint) or week_month_id or week_hint
                stage = str(upload["current_stage"] or "uploaded").strip() or "uploaded"
                headline = "PDFアップロード済み"
                if stage == "ingest_running":
                    headline = "取り込み処理中"
                elif upload_status in {"retry_wait", "error"}:
                    headline = "取り込み要確認"
                payloads.append(
                    {
                        "id": f"UPLOAD-{upload['id']}",
                        "uploaded_pdf_id": upload["id"],
                        "source_kind": "uploaded_pdf",
                        "ocr_job_id": None,
                        "facility": upload["facility_hint"],
                        "facility_name": upload["facility_name"],
                        "week": week_month_id,
                        "week_value": week_value,
                        "week_label": week_label,
                        "status": "アップロード済み",
                        "document": upload["storage_uri"],
                        "message_id": upload["message_id"],
                        "received_at": upload["received_at"],
                        "document_id": upload["current_document_id"],
                        "superseded_document_ids": [],
                        "lines_updated_at": None,
                        "archived_at": None,
                        "archived_by": None,
                        "is_archived": False,
                        "workflow_state": {
                            "state": "uploaded",
                            "headline": headline,
                            "primary_action": "取り込み状況を確認",
                            "blockers_json": [],
                            "warnings_json": [upload["last_error_code"]] if upload["last_error_code"] else [],
                        },
                        "upload_stage": stage,
                        "upload_status": upload["status"],
                        "upload_error": upload["last_error_message"],
                        "original_filename": upload["original_filename"],
                    }
                )
        payloads.sort(key=_order_list_sort_key, reverse=True)
        if normalized_limit is not None:
            payloads = payloads[:normalized_limit]
        if include_job_bindings:
            order_ids = [row["id"] for row in payloads if row.get("source_kind") != "uploaded_pdf"]
            job_bindings = get_recorded_order_job_bindings(order_ids, read_session=session)
            if job_bindings_out is not None:
                job_bindings_out.update(job_bindings)
            for row in payloads:
                if row.get("source_kind") != "uploaded_pdf":
                    row.update(recorded_order_job_fields(job_bindings.get(row["id"])))
        return payloads


def build_order_list_cursor(orders: list[dict]) -> dict[str, str] | None:
    if not orders:
        return None
    last = orders[-1]
    received_at = last.get("received_at")
    order_id = str(last.get("id") or "").strip()
    if not order_id:
        raise ValueError("order_list_cursor_identity_required")
    if not isinstance(received_at, datetime):
        if received_at is None or isinstance(received_at, str) and not received_at.strip():
            raise ValueError("order_list_cursor_datetime_required")
        if not isinstance(received_at, str):
            raise ValueError("order_list_cursor_datetime_invalid")
        raw_received_at = received_at.strip()
        try:
            date.fromisoformat(raw_received_at)
        except ValueError:
            pass
        else:
            raise ValueError("order_list_cursor_datetime_invalid")
        try:
            received_at = datetime.fromisoformat(raw_received_at.replace("Z", "+00:00"))
        except ValueError as exc:
            raise ValueError("order_list_cursor_datetime_invalid") from exc
    return {"received_at": received_at.isoformat(), "id": order_id}


def _order_list_sort_key(item: dict[str, Any]) -> tuple[datetime, str]:
    received_at = item.get("received_at")
    if isinstance(received_at, str):
        try:
            received_at = datetime.fromisoformat(received_at)
        except ValueError:
            received_at = None
    return (
        received_at if isinstance(received_at, datetime) else datetime.min,
        str(item.get("id") or ""),
    )


def list_orders(
    status: Optional[str] = None,
    *,
    include_archived: bool = True,
    limit: int | None = None,
):
    normalized_limit = _normalize_order_list_limit(limit)
    key = _orders_cache_key(status, include_archived, normalized_limit)
    now = time.monotonic()
    cached: list[dict] | None = None
    cached_at = 0.0
    with _orders_cache_lock:
        entry = _orders_cache.get(key)
        if entry:
            cached_at, cached = entry
    if cached is not None and now - cached_at < 30:
        return deepcopy(cached)
    orders = _fetch_orders(status, include_archived=include_archived, limit=normalized_limit)
    _store_orders_cache(key, orders)
    return orders


def list_orders_page(
    status: Optional[str] = None,
    *,
    include_archived: bool = True,
    limit: int | None = None,
    before_received_at: str | None = None,
    before_id: str | None = None,
    job_bindings_out: dict[str, dict[str, Any]] | None = None,
    only_unassigned: bool = False,
    include_job_bindings: bool = True,
) -> dict[str, Any]:
    normalized_limit = _normalize_order_list_limit(limit) or 100
    cursor_received_at = _parse_order_list_cursor_received_at(before_received_at)
    cursor_id = _normalize_order_list_cursor_id(before_id)
    if cursor_received_at is None and cursor_id:
        cursor_id = ""
    has_cursor = cursor_received_at is not None
    if not has_cursor and job_bindings_out is None and not only_unassigned and include_job_bindings:
        orders = list_orders(status=status, include_archived=include_archived, limit=normalized_limit)
    else:
        orders = _fetch_orders(
            status,
            include_archived=include_archived,
            limit=normalized_limit,
            before_received_at=cursor_received_at.isoformat() if cursor_received_at is not None else None,
            before_id=cursor_id,
            job_bindings_out=job_bindings_out,
            only_unassigned=only_unassigned,
            include_job_bindings=include_job_bindings,
        )
    has_more = normalized_limit is not None and len(orders) >= normalized_limit
    return {
        "orders": orders,
        "next_cursor": build_order_list_cursor(orders) if has_more else None,
        "has_more": has_more,
    }


def refresh_orders_cache(
    status: Optional[str] = None,
    *,
    include_archived: bool = True,
    limit: int | None = None,
) -> int:
    normalized_limit = _normalize_order_list_limit(limit)
    orders = _fetch_orders(status, include_archived=include_archived, limit=normalized_limit)
    key = _orders_cache_key(status, include_archived, normalized_limit)
    _store_orders_cache(key, orders)
    return len(orders)


def _order_week_group_value(order: Order) -> str:
    return _normalize_sheet_week_value(order.week_code) or _to_sheet_month_id(order.week_code) or ""


def _set_orders_archived_state(
    orders: list[Order],
    *,
    archived: bool,
    archived_by: str | None = None,
) -> tuple[list[str], datetime | None]:
    changed_order_ids: list[str] = []
    effective_archived_at = datetime.utcnow() if archived else None
    effective_archived_by = str(archived_by or "").strip() or None
    for order in orders:
        order_id = str(order.id or "").strip()
        if not order_id:
            continue
        if archived:
            if order.archived_at is not None:
                continue
            order.archived_at = effective_archived_at
            order.archived_by = effective_archived_by
        else:
            if order.archived_at is None:
                continue
            order.archived_at = None
            order.archived_by = None
        changed_order_ids.append(order_id)
    return changed_order_ids, effective_archived_at


def archive_order(
    order_id: str,
    *,
    archived_by: str | None = None,
) -> tuple[dict[str, Any] | None, str | None]:
    normalized_order_id = str(order_id or "").strip()
    if not normalized_order_id:
        return None, "order_not_found"
    with session_scope() as session:
        order = session.get(Order, normalized_order_id)
        if order is None:
            return None, "order_not_found"
        changed_order_ids, _ = _set_orders_archived_state(
            [order],
            archived=True,
            archived_by=archived_by,
        )
        archived_at, recorded_by = order.archived_at, order.archived_by
    _invalidate_orders_cache()
    return (
        {
            "order_id": normalized_order_id,
            "archived": True,
            "changed": bool(changed_order_ids),
            "archived_at": archived_at.isoformat() if archived_at else None,
            "archived_by": recorded_by,
        },
        None,
    )


def unarchive_order(order_id: str) -> tuple[dict[str, Any] | None, str | None]:
    normalized_order_id = str(order_id or "").strip()
    if not normalized_order_id:
        return None, "order_not_found"
    with session_scope() as session:
        order = session.get(Order, normalized_order_id)
        if order is None:
            return None, "order_not_found"
        changed_order_ids, _ = _set_orders_archived_state([order], archived=False)
    _invalidate_orders_cache()
    return (
        {
            "order_id": normalized_order_id,
            "archived": False,
            "changed": bool(changed_order_ids),
            "archived_at": None,
            "archived_by": None,
        },
        None,
    )


def _purge_order_runtime_state_in_session(session, order_ids: list[str]) -> dict[str, int]:
    normalized_order_ids = [str(item or "").strip() for item in order_ids if str(item or "").strip()]
    if not normalized_order_ids:
        return {}
    orders = session.execute(select(Order).where(Order.id.in_(normalized_order_ids))).scalars().all()
    document_ids: set[str] = set()
    for order in orders:
        current_document_id = str(order.current_document_id or "").strip()
        if current_document_id:
            document_ids.add(current_document_id)
        for document_id in order.superseded_document_ids or []:
            normalized_document_id = str(document_id or "").strip()
            if normalized_document_id:
                document_ids.add(normalized_document_id)
    documents = (
        session.execute(select(OrderDocument).where(OrderDocument.id.in_(sorted(document_ids)))).scalars().all()
        if document_ids
        else []
    )
    upload_message_ids: set[str] = set()
    upload_message_prefixes: set[str] = set()

    def add_upload_message_id(raw_value: object) -> None:
        token = str(raw_value or "").strip()
        if not token.startswith("upload:sha256:"):
            return
        upload_message_ids.add(token)
        if ":split:" in token:
            upload_message_prefixes.add(token.split(":split:", 1)[0])
        else:
            upload_message_prefixes.add(token)

    for order in orders:
        add_upload_message_id(order.message_id)
    for document in documents:
        add_upload_message_id(document.source_email_id)

    upload_pdf_filters = []
    if upload_message_ids:
        upload_pdf_filters.append(UploadedPdf.message_id.in_(sorted(upload_message_ids)))
    for prefix in sorted(upload_message_prefixes):
        upload_pdf_filters.append(UploadedPdf.message_id.like(f"{prefix}%"))

    uploaded_pdf_ids: list[str] = []
    if upload_pdf_filters:
        uploaded_pdf_ids = [
            str(item or "").strip()
            for item in session.execute(select(UploadedPdf.id).where(or_(*upload_pdf_filters))).scalars().all()
            if str(item or "").strip()
        ]

    ingest_job_filters = []
    if upload_message_ids:
        ingest_job_filters.append(IngestJob.id.in_(sorted(upload_message_ids)))
    for prefix in sorted(upload_message_prefixes):
        ingest_job_filters.append(IngestJob.id.like(f"{prefix}%"))

    statements = [
        ("label_rows", delete(LabelRow).where(LabelRow.order_id.in_(normalized_order_ids))),
        ("bags", delete(Bag).where(Bag.order_id.in_(normalized_order_ids))),
        ("delivery_notes", delete(DeliveryNote).where(DeliveryNote.order_id.in_(normalized_order_ids))),
        (
            "order_critical_decisions",
            delete(OrderCriticalDecision).where(OrderCriticalDecision.order_id.in_(normalized_order_ids)),
        ),
        (
            "order_current_states",
            delete(OrderCurrentState).where(OrderCurrentState.order_id.in_(normalized_order_ids)),
        ),
        (
            "order_workflow_states",
            delete(OrderWorkflowState).where(OrderWorkflowState.order_id.in_(normalized_order_ids)),
        ),
        (
            "order_confirmed_snapshots",
            delete(OrderConfirmedSnapshot).where(OrderConfirmedSnapshot.order_id.in_(normalized_order_ids)),
        ),
        (
            "order_sheet_patch_candidates",
            delete(OrderSheetPatchCandidate).where(OrderSheetPatchCandidate.order_id.in_(normalized_order_ids)),
        ),
        ("order_sheet_drafts", delete(OrderSheetDraft).where(OrderSheetDraft.order_id.in_(normalized_order_ids))),
        (
            "order_ocr_evidence_runs",
            delete(OrderOcrEvidenceRun).where(OrderOcrEvidenceRun.order_id.in_(normalized_order_ids)),
        ),
        ("order_ocr_revisions", delete(OrderOcrRevision).where(OrderOcrRevision.order_id.in_(normalized_order_ids))),
        ("order_ocr_cache", delete(OrderOcrCache).where(OrderOcrCache.order_id.in_(normalized_order_ids))),
        (
            "order_menu_snapshots",
            delete(OrderMenuSnapshot).where(OrderMenuSnapshot.order_id.in_(normalized_order_ids)),
        ),
        ("order_lines", delete(OrderLine).where(OrderLine.order_id.in_(normalized_order_ids))),
        ("ocr_jobs", delete(OcrJob).where(OcrJob.order_id.in_(normalized_order_ids))),
    ]
    if uploaded_pdf_ids:
        statements.append(
            (
                "uploaded_pdf_attempts",
                delete(UploadedPdfAttempt).where(UploadedPdfAttempt.uploaded_pdf_id.in_(uploaded_pdf_ids)),
            )
        )
    if upload_pdf_filters:
        statements.append(("uploaded_pdfs", delete(UploadedPdf).where(or_(*upload_pdf_filters))))
    if ingest_job_filters:
        statements.append(("ingest_jobs", delete(IngestJob).where(or_(*ingest_job_filters))))
    counts: dict[str, int] = {}
    for name, statement in statements:
        result = session.execute(statement)
        counts[name] = int(result.rowcount or 0)
    return counts


def archive_orders_for_week(
    week_value: str,
    *,
    order_ids: list[str] | None = None,
    archived_by: str | None = None,
    purge_runtime_state: bool = False,
) -> tuple[dict[str, Any] | None, str | None]:
    normalized_week = str(week_value or "").strip()
    if not normalized_week or normalized_week == "unresolved":
        return None, "invalid_week"
    normalized_order_ids = [str(item or "").strip() for item in (order_ids or []) if str(item or "").strip()]
    now = datetime.utcnow()
    with session_scope() as session:
        if normalized_order_ids:
            matched = session.execute(select(Order).where(Order.id.in_(normalized_order_ids))).scalars().all()
            matched_ids = {str(order.id or "") for order in matched}
            if matched_ids != set(normalized_order_ids):
                return None, "week_not_found"
        else:
            matched = [
                order
                for order in session.execute(select(Order)).scalars().all()
                if _order_week_group_value(order) == normalized_week
            ]
        if not matched:
            return None, "week_not_found"
        archived_order_ids, archived_at = _set_orders_archived_state(
            matched,
            archived=True,
            archived_by=archived_by,
        )
        purge_counts = (
            _purge_order_runtime_state_in_session(session, [str(order.id or "") for order in matched])
            if purge_runtime_state
            else {}
        )
    _invalidate_orders_cache()
    return (
        {
            "week_value": normalized_week,
            "archived_count": len(archived_order_ids),
            "archived_order_ids": archived_order_ids,
            "archived_at": archived_at.isoformat() if archived_at else now.isoformat(),
            "archived_by": str(archived_by or "").strip() or None,
            "purged_runtime_state": bool(purge_runtime_state),
            "purge_counts": purge_counts,
        },
        None,
    )


def unarchive_orders_for_week(
    week_value: str,
    *,
    order_ids: list[str] | None = None,
) -> tuple[dict[str, Any] | None, str | None]:
    normalized_week = str(week_value or "").strip()
    if not normalized_week or normalized_week == "unresolved":
        return None, "invalid_week"
    normalized_order_ids = [str(item or "").strip() for item in (order_ids or []) if str(item or "").strip()]
    with session_scope() as session:
        if normalized_order_ids:
            matched = session.execute(select(Order).where(Order.id.in_(normalized_order_ids))).scalars().all()
            matched_ids = {str(order.id or "") for order in matched}
            if matched_ids != set(normalized_order_ids):
                return None, "week_not_found"
        else:
            matched = [
                order
                for order in session.execute(select(Order)).scalars().all()
                if _order_week_group_value(order) == normalized_week
            ]
        if not matched:
            return None, "week_not_found"
        restored_order_ids, _ = _set_orders_archived_state(matched, archived=False)
    _invalidate_orders_cache()
    return (
        {
            "week_value": normalized_week,
            "restored_count": len(restored_order_ids),
            "restored_order_ids": restored_order_ids,
        },
        None,
    )


def _line_period_query(start, end, facility_id, status):
    query = (
        select(Order, OrderLine.date, func.count(OrderLine.id).label("line_count"))
        .join(OrderLine, Order.id == OrderLine.order_id)
        .where(OrderLine.date.between(start, end))
        .group_by(Order.id, OrderLine.date)
        .order_by(Order.received_at.desc(), Order.id.desc(), OrderLine.date)
    )
    if facility_id:
        query = query.where(Order.facility_code == facility_id)
    if status:
        query = query.where(Order.status == status)
    return query


def output_order_dates(start, end, *, status=None):
    query = _line_period_query(start, end, None, status).with_only_columns(Order.id, OrderLine.date)
    dates = {}
    with session_scope() as session:
        for order_id, day in session.execute(query):
            dates.setdefault(order_id, set()).add(day)
    return dates


def list_orders_by_line_date(
    target_date: date,
    facility_id: Optional[str] = None,
    status: Optional[str] = None,
    *, end_date: date | None = None,
) -> list[dict]:
    with session_scope() as session:
        query = _line_period_query(target_date, end_date or target_date, facility_id, status)
        rows = session.execute(query).all()
        # Preserve first appearance and the last matching day's displayed count.
        rows.sort(key=lambda row: row[1])
        result = {}
        for order, _, line_count in rows:
            if order.id not in result:
                result[order.id] = serialize_order_summary(order)
            result[order.id]["line_count"] = int(line_count or 0)
        return list(result.values())


def update_lines(
    order_id: str,
    lines: list,
    *,
    expected_lines_updated_at: str | None = None,
    enforce_conflict_guard: bool = False,
) -> bool | tuple[bool, str | None]:
    event_context: dict[str, Any] | None = None
    with session_scope() as session:
        order = session.get(Order, order_id)
        if not order:
            return (False, "order_not_found") if enforce_conflict_guard else False
        if enforce_conflict_guard:
            conflict = _lines_timestamp_conflict_detail(
                current_lines_updated_at=order.lines_updated_at,
                expected_lines_updated_at=expected_lines_updated_at,
            )
            if conflict is not None:
                return False, conflict["error"]
        normalized_lines = _ensure_unique_line_ids(lines)
        # wipe existing
        session.execute(delete(OrderLine).where(OrderLine.order_id == order_id))
        for line in normalized_lines:
            session.add(
                OrderLine(
                    id=line.get("id") or _make_line_id(),
                    order_id=order_id,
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
        logger.info("Order lines updated", order_id=order_id)
        event_context = {
            "fac": order.facility_code,
            "wek": order.week_code,
            "line_count": len(normalized_lines),
        }
    if event_context:
        record_event(
            "order_lines_update",
            actor="system",
            target=order_id,
            fac=event_context.get("fac"),
            wek=event_context.get("wek"),
            metadata={"line_count": event_context.get("line_count", 0)},
        )
    _invalidate_orders_cache()
    _invalidate_current_sheet_state_after_order_lines_write(order_id)
    try:
        workflow_state_service.refresh_workflow_state(order_id)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Workflow state refresh failed after lines update", order_id=order_id, error=str(exc))
    return (True, None) if enforce_conflict_guard else True


def _build_menu_snapshot(order: Order, *, session: Any = None) -> dict:
    session_kwargs = {"session": session} if session is not None else {}
    return _build_menu_snapshot_from_lines(
        facility_code=order.facility_code,
        week_code=order.week_code,
        lines=[
            {
                "menu_name": line.menu_name,
                "daypart": line.daypart,
            }
            for line in (order.lines or [])
        ],
        **session_kwargs,
    )


def _build_menu_snapshot_from_lines(
    *,
    facility_code: str | None,
    week_code: str | None,
    lines: list[dict[str, Any]] | None,
    session: Any = None,
) -> dict:
    names = sorted(
        {
            str(line.get("menu_name") or "").strip()
            for line in (lines or [])
            if isinstance(line, dict) and str(line.get("menu_name") or "").strip()
        }
    )
    items: list[dict] = []
    if week_code:
        items = _collect_menu_items_for_week(week_code, facility_code, session=session) if session is not None else _collect_menu_items_for_week(week_code, facility_code)
    item_map: dict[str, list[dict]] = {}
    for item in items:
        name = str(item.get("name") or "").strip()
        if name:
            item_map.setdefault(name, []).append(item)
    defaults = menu_service.resolve_menu_defaults_in_session(session, names, facility_code)[0] if session is not None else menu_service.resolve_menu_defaults(names, facility_code)
    line_seed_fields = {
        "daypart": "daypart",
        "menu_category": "category",
        "menu_qty_per_serving": "qty_per_serving",
        "menu_unit_type": "unit_type",
        "menu_bag_max_qty": "bag_max_qty",
        "menu_bag_max_unit": "bag_max_unit",
        "menu_temp_type": "temp_type",
        "condiments": "condiments",
    }
    line_seed_values: dict[str, dict[str, object]] = {}
    for line in (lines or []):
        if not isinstance(line, dict):
            continue
        name = str(line.get("menu_name") or "").strip()
        if not name:
            continue
        name_payload = line_seed_values.setdefault(name, {})
        for source_field, target_field in line_seed_fields.items():
            value = line.get(source_field)
            if _is_blank_menu_value(value):
                continue
            bucket = name_payload.setdefault(target_field, set())
            if isinstance(value, list):
                bucket.add(json.dumps(value, ensure_ascii=False, sort_keys=True))
            else:
                bucket.add(value)
    snapshot_items: dict[str, dict] = {}
    for name in names:
        line_contexts = [line for line in (lines or []) if isinstance(line, dict) and str(line.get("menu_name") or "").strip() == name]
        item_candidates = item_map.get(name, [])
        item = {}
        if len(item_candidates) == 1:
            item = item_candidates[0]
        elif item_candidates and line_contexts:
            line_dayparts = {str(line.get("daypart") or "").strip() for line in line_contexts if str(line.get("daypart") or "").strip()}
            exact_items = [
                candidate
                for candidate in item_candidates
                if str(candidate.get("daypart") or "").strip() in line_dayparts
            ]
            if len(exact_items) == 1:
                item = exact_items[0]
        fallback = defaults.get(name, {})
        payload: dict[str, object] = {}
        for field in (
            "unit_type",
            "qty_per_serving",
            "temp_type",
            "daypart",
            "category",
            "bag_max_qty",
            "bag_max_unit",
            "condiments",
        ):
            seed_values = line_seed_values.get(name, {}).get(field)
            if isinstance(seed_values, set) and len(seed_values) == 1:
                seeded = next(iter(seed_values))
                if field == "condiments" and isinstance(seeded, str):
                    try:
                        value = json.loads(seeded)
                    except Exception:
                        value = seeded
                else:
                    value = seeded
            else:
                value = None
            if _is_blank_menu_value(value):
                value = item.get(field)
            if _is_blank_menu_value(value):
                value = fallback.get(field)
            if value is not None:
                payload[field] = value
        snapshot_items[name] = payload
    return {
        "version": 1,
        "generated_at": datetime.utcnow().isoformat(),
        "menu_items": snapshot_items,
    }


def get_order_menu_snapshot(order_id: str) -> dict | None:
    with session_scope() as session:
        snapshot = (
            session.execute(
                select(OrderMenuSnapshot).where(OrderMenuSnapshot.order_id == order_id)
            )
            .scalars()
            .first()
        )
        if not snapshot:
            return None
        return snapshot.snapshot_json


def get_order_by_id(order_id: str, *, allow_unresolved_menu_amount: bool = False, read_session: Any = None,
                    include_navigation: bool = True):
    with (nullcontext(read_session) if read_session is not None else session_scope()) as session:
        order = session.get(Order, order_id)
        if not order:
            return None
        payload = serialize_order(order, allow_unresolved_menu_amount=allow_unresolved_menu_amount,
                                  include_navigation=include_navigation)
        selection = _resolve_order_current_week_selection(order)
        stored_week_value = str(selection.get("stored_week_value") or "").strip() or None
        resolved_week_value = str(selection.get("resolved_week_value") or "").strip() or None
        resolved_week_label = str(selection.get("resolved_week_label") or "").strip() or None
        payload["stored_week_value"] = stored_week_value or payload.get("week_value")
        payload["persisted_week_value"] = resolved_week_value or payload.get("week_value")
        if resolved_week_value:
            payload["week_value"] = resolved_week_value
            payload["week_label"] = resolved_week_label or _format_sheet_week_label(resolved_week_value)
        return payload


def get_order_for_output_read(order_id: str, *, read_session: Any = None, include_navigation: bool = True):
    from src.services.initial_saved_import_service import get_binding

    with (nullcontext(read_session) if read_session is not None else session_scope()) as session:
        if session.get(Order, order_id) is None:
            return None
        binding = get_binding(session, order_id)
        return get_order_by_id(
            order_id, read_session=session,
            allow_unresolved_menu_amount=binding is not None,
            include_navigation=include_navigation,
        )


def get_order_hakodate_canonical_manifest_item(order_id: str) -> tuple[dict[str, Any] | None, str | None]:
    with session_scope() as session:
        order = session.get(Order, order_id)
        if not order:
            return None, "order_not_found"
        facility_id = str(order.facility_code or "").strip()
    payload = _load_order_ocr_cache(order_id)
    pipeline = payload.get("hakodate_canonical_pipeline") if isinstance(payload, dict) else None
    return {
        "order_id": order_id,
        "facility_id": facility_id,
        "manifest_item": None,
        "has_manifest_item": False,
        "manifest_deprecated": True,
        "live_source": "live_order_facility_source_workbook",
        "hakodate_canonical_pipeline": pipeline if isinstance(pipeline, dict) else None,
    }, None


def _save_order_ocr_cache(
    order_id: str,
    payload: dict,
    *,
    job_id: str | None = None,
    synchronous_write_input: dict[str, Any] | None = None,
    augment_hakodate_artifacts: bool = True,
    persist_evidence: bool = False,
    refresh_workflow: bool = True,
    write_session: Any = None,
) -> dict[str, Any] | None:
    normalized_job_id = str(job_id or "").strip()
    if normalized_job_id and synchronous_write_input is not None:
        return None
    if not normalized_job_id and not isinstance(synchronous_write_input, dict):
        return None
    # Evidence publication belongs to the producer transaction, never this cache.
    if persist_evidence:
        return None
    next_payload = dict(payload) if isinstance(payload, dict) else {}
    if synchronous_write_input is not None:
        captured_config = deepcopy(synchronous_write_input["configured_input"])
    else:
        from src.services.workflow_attempt_guard_service import processing_start_configured_input
        captured_config = processing_start_configured_input()
    config_service._validate_authored_facility_config(captured_config["facility"], None)
    template = deepcopy(captured_config["facility"]["fax_template"])
    if template is None:
        raise ValueError("authored_fax_template_unresolved")
    annotated_payload = _annotate_payload_with_template_field_schema(next_payload, template)
    if isinstance(annotated_payload, dict):
        next_payload = annotated_payload
    if augment_hakodate_artifacts:
        next_payload = _augment_hakodate_ocr_payload_artifacts(
            order_id=order_id,
            payload=next_payload,
            template=template,
            selected_pdf_receipt=(synchronous_write_input or {}).get("selected_pdf_receipt"),
            configured_input=captured_config,
            synchronous_write_input=synchronous_write_input,
        )
    if (next_payload.get("hakodate_canonical_pipeline") or {}).get("status") == "blocked":
        return None
    if not _payload_has_hakodate_output_content(next_payload, order_id=order_id):
        return None
    try:
        with (nullcontext(write_session) if write_session is not None else session_scope()) as session:
            if normalized_job_id:
                write_allowed = _workflow_attempt_write_fence(session, normalized_job_id, order_id)
            else:
                write_allowed = _synchronous_cache_write_fence(
                    session,
                    order_id,
                    synchronous_write_input,
                )
            if not write_allowed:
                return None
            receipt = (synchronous_write_input or {}).get("selected_pdf_receipt") or processing_start_pdf_receipt()
            _validate_hakodate_owned_artifacts(next_payload, _hakodate_owned_source(captured_config, receipt, synchronous_write_input))
            cache = session.get(OrderOcrCache, order_id)
            if not cache:
                cache = OrderOcrCache(order_id=order_id)
                session.add(cache)
            existing_payload = cache.payload if isinstance(cache.payload, dict) else {}
            # Operator revisions retain their own lineage, never the new producer's authority.
            next_payload.pop("_edited_ocr", None)
            if isinstance(existing_payload.get("_edited_ocr"), dict):
                next_payload["_edited_ocr"] = deepcopy(existing_payload["_edited_ocr"])
            cache.payload = next_payload
            cache.updated_at = datetime.utcnow()
            execution_input = current_nonworkflow_execution()
            if execution_input is not None:
                advance_nonworkflow_order_input(session, execution_input, session.get(Order, order_id))
    except Exception as exc:  # noqa: BLE001
        logger.warning("Order OCR cache save failed", order_id=order_id, error=str(exc))
        return None
    if refresh_workflow and write_session is None:
        try:
            workflow_state_service.refresh_workflow_state(order_id)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Workflow state refresh failed after OCR cache save", order_id=order_id, error=str(exc))
    return {}


def _load_order_ocr_cache(order_id: str) -> Optional[dict]:
    try:
        with session_scope() as session:
            cache = session.get(OrderOcrCache, order_id)
            if not cache:
                return None
            return cache.payload if isinstance(cache.payload, dict) else None
    except Exception as exc:  # noqa: BLE001
        logger.warning("Order OCR cache load failed", order_id=order_id, error=str(exc))
        return None


def get_cached_ocr_payload(order_id: str) -> Optional[dict]:
    return evidence_manifest_service.ensure_evidence_manifest(_load_order_ocr_cache(order_id))


def persist_ocr_evidence_run(
    order_id: str,
    payload: dict[str, Any] | None,
    *,
    schema_version: str = "v1_legacy",
    producer_version: str | None = None,
    status: str = "ready",
    source: str | None = None,
    workflow_job_id: str | None = None,
    refresh_workflow: bool = True,
    result_disposition: str | None = None,
    write_session: Any = None,
) -> Optional[dict]:
    normalized_job_id = str(workflow_job_id or "").strip()
    workflow_attempt_id = _workflow_ocr_attempt_id.get()
    expected_workflow_revision = _workflow_ocr_revision.get()
    if (workflow_attempt_id is not None or expected_workflow_revision is not None) and not normalized_job_id:
        return None
    with (nullcontext(write_session) if write_session is not None else session_scope()) as session:
        if normalized_job_id:
            write_allowed = _workflow_attempt_write_fence(session, normalized_job_id, order_id)
        else:
            write_allowed = lock_actual_write_ownership(
                session,
                job_id=None,
                workflow_attempt_id=None,
                order_id=order_id,
                expected_workflow_revision=None,
            )
        if not write_allowed:
            return None
        captured_config = processing_start_configured_input() if normalized_job_id else None
        if status == "ready" and isinstance(payload, dict) and _payload_has_hakodate_output_content(payload, order_id=order_id):
            _validate_hakodate_owned_artifacts(payload, _hakodate_owned_source(captured_config, processing_start_pdf_receipt()))
        order = session.get(Order, order_id)
        facility_id = str(getattr(order, "facility_code", "") or "").strip() if order is not None else ""
        from src.services.workflow_attempt_guard_service import processing_start_read_input

        original_order = processing_start_read_input().get("order") or {}
        captured_template_version_id = str(original_order.get("template_version_id") or "").strip()
        if (not captured_template_version_id or order is None
                or original_order.get("id") != order.id
                or original_order.get("facility_code") != facility_id
                or order.template_version_id != captured_template_version_id):
            raise ValueError("original_template_capture_missing_or_mismatched")
    prepared_payload = dict(payload) if isinstance(payload, dict) else payload
    template = captured_config["facility"]["fax_template"] if captured_config is not None else None
    if isinstance(prepared_payload, dict):
        annotated_payload = _annotate_payload_with_template_field_schema(prepared_payload, template)
        if isinstance(annotated_payload, dict):
            prepared_payload = annotated_payload
    persisted = ocr_evidence_service.persist_evidence_run(
        order_id=order_id,
        payload=prepared_payload,
        schema_version=schema_version,
        producer_version=producer_version,
        status=status,
        source=source,
        workflow_attempt_id=workflow_attempt_id,
        workflow_job_id=normalized_job_id or None,
        expected_workflow_revision=expected_workflow_revision,
        template_version_id=captured_template_version_id,
        result_disposition=result_disposition,
        write_session=write_session,
    )
    if persisted is not None and refresh_workflow and write_session is None:
        try:
            workflow_state_service.refresh_workflow_state(order_id)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Workflow state refresh failed after evidence persist", order_id=order_id, error=str(exc))
    return persisted


def get_latest_ocr_evidence_run(order_id: str, *, backfill_from_cache: bool = False) -> Optional[dict]:
    if backfill_from_cache:
        raise LegacyOcrEvidenceFallbackDisabledError(
            "legacy OCR cache backfill is disabled; use an explicit repair command instead"
        )
    latest = ocr_evidence_service.get_latest_evidence_run(order_id)
    return latest


def _resolve_active_ocr_evidence_run(order_id: str) -> Optional[dict]:
    return ocr_evidence_service.get_selected_evidence_run(order_id)


def get_ocr_evidence_run(evidence_run_id: str) -> Optional[dict]:
    return ocr_evidence_service.get_evidence_run(evidence_run_id)


def _load_order_ocr_cache_map(order_ids: list[str]) -> dict[str, dict[str, Any]]:
    normalized_ids = [str(item).strip() for item in (order_ids or []) if str(item).strip()]
    if not normalized_ids:
        return {}
    try:
        with session_scope() as session:
            rows = (
                session.execute(
                    select(OrderOcrCache).where(OrderOcrCache.order_id.in_(normalized_ids))
                )
                .scalars()
                .all()
            )
            return {
                cache.order_id: cache.payload
                for cache in rows
                if isinstance(cache.payload, dict)
            }
    except Exception as exc:  # noqa: BLE001
        logger.warning("Order OCR cache bulk load failed", order_ids=normalized_ids[:20], error=str(exc))
        return {}
