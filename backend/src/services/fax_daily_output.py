"""Read only the confirmed orders bound to this week's approved FAX batch."""
from datetime import date
from sqlalchemy import select
from src.db import session_scope
from src.models.document import OrderDocument
from src.models.order import Order
from src.models.order_workflow_state import OrderWorkflowState
from src.models.uploaded_pdf import UploadedPdf
from src.services.output_builder import build_daily_output_bundle


def confirmed_sources(week, targets):
    expected = {item.fax_id: (item.order_id, item.revision) for item in targets}
    if not expected or len(expected) != len(targets) or len({item.order_id for item in targets}) != len(targets):
        raise ValueError("fax_batch_invalid")
    with session_scope() as session:
        rows = session.execute(select(UploadedPdf.id, Order.id, OrderWorkflowState.revision,
                                      OrderWorkflowState.confirmed_snapshot_id)
            .join(Order, UploadedPdf.current_order_id == Order.id)
            .join(OrderDocument, OrderDocument.id == Order.current_document_id)
            .join(OrderWorkflowState, OrderWorkflowState.order_id == Order.id)
            .where(UploadedPdf.id.in_(expected), UploadedPdf.week_hint == week, Order.week_code == week,
                   UploadedPdf.current_document_id == Order.current_document_id, UploadedPdf.facility_hint == Order.facility_code,
                   OrderDocument.source_email_id == UploadedPdf.message_id, OrderDocument.storage_uri == UploadedPdf.storage_uri,
                   Order.archived_at.is_(None), Order.status == "確定", OrderWorkflowState.state == "confirmed",
                   OrderWorkflowState.confirmed_snapshot_id.is_not(None))).all()
    if {fax: (order, revision) for fax, order, revision, _ in rows} != expected:
        raise ValueError("fax_batch_changed")
    return {order: snapshot for _, order, _, snapshot in rows}


def daily_zip(day: date, week: str, targets):
    start, end = map(date.fromisoformat, week.partition("@")[2].split("~"))
    if (week != f"{start.isoformat()[:7]}@{start}~{end}" or start.weekday() != 6
            or (end - start).days != 6 or not start <= day <= end):
        raise ValueError("fax_week_invalid")
    sources = confirmed_sources(week, targets)
    path, report = build_daily_output_bundle(day, status="確定", bundle_type="both", order_ids=set(sources))
    if not report["items"] or any(item["status"] != "ok" or len(item["files"]) != 2
                                  or not set(item["order_ids"]) <= sources.keys() for item in report["items"]):
        raise ValueError("fax_daily_incomplete")
    if sources != confirmed_sources(week, targets):
        raise ValueError("fax_batch_changed")
    return path
