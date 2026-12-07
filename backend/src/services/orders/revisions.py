"""Sheet revision persistence and conflict checks."""

from typing import Any
from contextlib import nullcontext
from copy import deepcopy
from loguru import logger
from uuid import uuid4
from datetime import datetime
from sqlalchemy import select
from src.db import session_scope
from src.models.order import Order
from src.models.order_ocr_cache import OrderOcrCache
from src.models.order_ocr_evidence_run import OrderOcrEvidenceRun  # noqa: F401
from src.models.order_workflow_state import OrderWorkflowState  # noqa: F401
from src.services import ocr_sheet_revision_service
from src.services import ocr_revision_store
from src.services import ocr_evidence_service
from src.services.workflow_attempt_guard_service import (
    current_nonworkflow_execution,
)
from .primitives import (
    _build_markdown_table_string,
    _field_label,
    _field_value_to_str,
    _normalize_compare_timestamp,
    _parse_revision_datetime,
    _sanitize_revision_rows,
    _snapshot_raw_ocr_payload,
)
from .runtime import (
    _invalidate_orders_cache,
    _synchronous_cache_write_fence,
    _workflow_attempt_write_fence,
    _workflow_ocr_attempt_id,
    _workflow_ocr_job_id,
    _workflow_ocr_revision,
)
from .sheet_cells import _sanitize_semantic_sheet_rows


def _normalize_sheet_revision_snapshot(
    *,
    fields: object,
    header: object,
    rows_payload: object,
    row_ids: object,
) -> dict[str, Any]:
    return ocr_sheet_revision_service.normalize_sheet_revision_snapshot(
        fields=fields,
        header=header,
        rows_payload=rows_payload,
        row_ids=row_ids,
        field_label=_field_label,
        field_value_to_str=_field_value_to_str,
    )


def _sheet_digest(
    *,
    fields: object,
    header: object,
    rows_payload: object,
    row_ids: object,
) -> str:
    return ocr_sheet_revision_service.sheet_digest(
        fields=fields,
        header=header,
        rows_payload=rows_payload,
        row_ids=row_ids,
        field_label=_field_label,
        field_value_to_str=_field_value_to_str,
    )


def _select_order_sheet_revision(
    *,
    order_id: str,
    payload: dict[str, Any] | None,
    exact_only: bool = False,
) -> dict[str, Any] | None:
    with session_scope() as session:
        workflow = session.get(OrderWorkflowState, order_id)
        if workflow is None or not workflow.evidence_run_id:
            return None
        evidence = session.get(OrderOcrEvidenceRun, workflow.evidence_run_id)
        if (
            evidence is None or evidence.order_id != order_id
            or evidence.template_version_id != workflow.template_version_id
            or not ocr_evidence_service.evidence_run_is_selectable(evidence)
        ):
            return None
        cache = session.get(OrderOcrCache, order_id)
        edited = (cache.payload or {}).get("_edited_ocr") if cache is not None else None
        if not isinstance(edited, dict) or edited.get("base_evidence_run_id") != evidence.id:
            return None
        revision_id = str(edited.get("selected_revision_id") or "").strip()
        revision = ocr_revision_store.get_revision(order_id, revision_id, session=session) if revision_id else None
        if (
            not isinstance(revision, dict)
            or revision.get("base_evidence_run_id") != evidence.id
            or revision.get("workflow_job_id")
            or revision.get("draft_from_reparse_reject")
            or revision.get("auto_apply_blocked")
        ):
            return None
        if exact_only and revision.get("sheet_save_mode") != "exact":
            return None
        return revision
    return None


def _load_order_sheet_revisions(
    *,
    order_id: str,
    payload: dict[str, Any] | None,
    limit: int = 20,
) -> tuple[list[dict[str, Any]], dict[str, Any] | None]:
    cached_raw_output: dict[str, Any] | None = None
    if isinstance(payload, dict):
        edited = payload.get("_edited_ocr")
        if isinstance(edited, dict):
            raw_output = edited.get("raw_output")
            if isinstance(raw_output, dict):
                cached_raw_output = raw_output
    persisted_revisions = ocr_revision_store.list_revisions(order_id, limit=limit)
    return list(reversed(persisted_revisions)), cached_raw_output


def _load_ocr_history_diagnostics(order_id: str) -> dict[str, Any]:
    # These stores explain OCR activity, but neither is a revision archive.
    with session_scope() as session:
        cache = session.get(OrderOcrCache, order_id)
        payload = cache.payload if cache is not None else None
        evidence = session.execute(
            select(OrderOcrEvidenceRun)
            .where(OrderOcrEvidenceRun.order_id == order_id, OrderOcrEvidenceRun.status != "repair_blocked")
            .order_by(OrderOcrEvidenceRun.created_at.desc(), OrderOcrEvidenceRun.id.desc())
            .limit(1)
        ).scalar_one_or_none()
        record = {column.name: getattr(evidence, column.name) for column in OrderOcrEvidenceRun.__table__.columns if column.computed is None} if evidence is not None else None
    return {
        "cache": {"source": "order_ocr_cache", "payload": payload},
        "latest_evidence": {
            "source": "order_ocr_evidence_runs",
            "record": record,
        },
    }


def _append_edited_ocr_revision(
    *,
    order_id: str,
    ui_mode: str | None,
    fields: list[str],
    header: list[str],
    rows_payload: object,
    row_ids: list[str],
    before_digest: str,
    after_digest: str,
    revision_meta: dict[str, Any] | None = None,
    workflow_job_id: str | None = None,
    synchronous_write_input: dict[str, Any] | None = None,
    write_session: Any = None,
) -> dict[str, Any] | None:
    if not fields:
        return
    normalized_job_id = str(workflow_job_id or _workflow_ocr_job_id.get() or "").strip()
    if normalized_job_id and synchronous_write_input is not None:
        return None
    if _workflow_ocr_attempt_id.get() is not None and not normalized_job_id:
        return
    if not normalized_job_id and not isinstance(synchronous_write_input, dict):
        return None
    resolved_revision_meta = dict(revision_meta) if isinstance(revision_meta, dict) else {}
    raw_output_override = (
        resolved_revision_meta.pop("raw_output_override", None)
        if isinstance(resolved_revision_meta.get("raw_output_override"), dict)
        else None
    )
    revision_rows = _sanitize_semantic_sheet_rows(
        rows_payload=_sanitize_revision_rows(rows_payload=rows_payload, fields=fields),
        fields=fields,
    )
    revision_header = [str(cell or "").strip() for cell in (header or fields)]
    if len(revision_header) < len(fields):
        revision_header.extend(fields[len(revision_header) :])
    revision_markdown = _build_markdown_table_string(revision_header, revision_rows)
    revision = {
        "revision_id": f"OCRREV{uuid4().hex[:10]}",
        "edited_at": datetime.utcnow().isoformat(),
        "ui_mode": ui_mode or "unknown",
        "fields": fields,
        "header": revision_header,
        "row_ids": row_ids[: len(revision_rows)],
        "rows": revision_rows,
        "row_count": len(revision_rows),
        "before_digest": before_digest,
        "after_digest": after_digest,
        "changed": before_digest != after_digest,
        "markdown": revision_markdown,
    }
    if resolved_revision_meta:
        revision.update(resolved_revision_meta)
    try:
        with (nullcontext(write_session) if write_session is not None else session_scope()) as session:
            fence_job_id = normalized_job_id or _workflow_ocr_job_id.get()
            if fence_job_id:
                if not _workflow_attempt_write_fence(session, fence_job_id, order_id):
                    return
            else:
                if not _synchronous_cache_write_fence(session, order_id, synchronous_write_input):
                    return
            revision["workflow_job_id"] = fence_job_id
            revision["workflow_attempt_id"] = _workflow_ocr_attempt_id.get()
            revision["workflow_revision"] = _workflow_ocr_revision.get()
            if fence_job_id:
                evidence_id = str(resolved_revision_meta.get("base_evidence_run_id") or "").strip()
                evidence = session.get(OrderOcrEvidenceRun, evidence_id) if evidence_id else None
                provenance = (evidence.payload_json or {}).get("_ocr_execution") if evidence is not None else None
                if (
                    evidence is None or evidence.order_id != order_id
                    or not isinstance(provenance, dict)
                    or provenance.get("evidence_run_id") != evidence_id
                    or provenance.get("job_id") != fence_job_id
                    or provenance.get("workflow_attempt_id") != _workflow_ocr_attempt_id.get()
                    or provenance.get("workflow_revision") != _workflow_ocr_revision.get()
                    or (
                        current_nonworkflow_execution() is not None
                        and provenance.get("nonworkflow_execution_id") != current_nonworkflow_execution().get("execution_id")
                    )
                ):
                    return None
                revision["result_disposition"] = provenance.get("disposition")
                revision["execution_lineage"] = deepcopy(provenance)
            if isinstance(synchronous_write_input, dict):
                revision["base_evidence_run_id"] = synchronous_write_input.get("evidence_run_id")
                revision["input_workflow_revision"] = synchronous_write_input.get("workflow_revision")
                revision["input_draft_id"] = synchronous_write_input.get("draft_id")
            ocr_revision_store.append_revision(
                order_id, revision, session=session,
                synchronous_write_input=synchronous_write_input,
            )
            if fence_job_id:
                # Pipeline revisions are review archives, not an operator sheet selection.
                session.flush()
                return {"written_revision": deepcopy(revision)}
            cache = session.get(OrderOcrCache, order_id)
            if not cache:
                cache = OrderOcrCache(order_id=order_id, payload={})
                session.add(cache)
            payload = deepcopy(cache.payload) if isinstance(cache.payload, dict) else {}
            edited = payload.get("_edited_ocr")
            if not isinstance(edited, dict):
                edited = {}
            authoritative_raw_output = _snapshot_raw_ocr_payload(payload)
            raw_output = edited.get("raw_output")
            if isinstance(raw_output_override, dict):
                raw_output = raw_output_override
            elif bool(resolved_revision_meta.get("reparse_applied")) and authoritative_raw_output:
                raw_output = authoritative_raw_output
            elif not isinstance(raw_output, dict):
                raw_output = authoritative_raw_output
            revisions = edited.get("revisions")
            if not isinstance(revisions, list):
                revisions = []
            revisions = [item for item in revisions if isinstance(item, dict)]
            revisions.append(revision)
            revisions = revisions[-20:]
            edited["raw_output"] = raw_output
            edited["latest"] = revision
            edited["selected_revision_id"] = revision["revision_id"]
            edited["base_evidence_run_id"] = revision["base_evidence_run_id"]
            edited["revisions"] = revisions
            payload["_edited_ocr"] = edited
            payload.pop("edited_table", None)
            if str(payload.get("ocr_source") or "").strip().lower() == "edited":
                payload.pop("ocr_source", None)
            cache.payload = payload
            cache.updated_at = datetime.utcnow()
            session.flush()
            next_write_input = deepcopy(synchronous_write_input) if isinstance(synchronous_write_input, dict) else {}
            if next_write_input:
                # Advance only our own cache write, never re-read a replacement input.
                next_write_input["cache_exists"] = True
                next_write_input["cache_updated_at"] = cache.updated_at
                next_write_input["input_versions"]["cache"] = deepcopy(
                    {column.key: getattr(cache, column.key) for column in cache.__table__.columns}
                )
                next_write_input["written_revision"] = deepcopy(revision)
        _invalidate_orders_cache()
        return next_write_input
    except Exception as exc:  # noqa: BLE001
        if write_session is not None:
            raise
        logger.warning("OCR edited revision save failed", order_id=order_id, error=str(exc))
        return None


def _sync_edited_ocr_latest_from_canonical_revision(
    *,
    order_id: str,
    payload: dict[str, Any] | None,
    template: dict[str, Any] | None = None,
) -> tuple[dict[str, Any] | None, bool]:
    if not isinstance(payload, dict):
        return payload, False
    latest_revision = _select_order_sheet_revision(
        order_id=order_id,
        payload=payload,
        exact_only=False,
    )
    if not isinstance(latest_revision, dict):
        return payload, False
    latest_mode = str(latest_revision.get("sheet_save_mode") or "").strip().lower()
    preferred_raw_output: dict[str, Any] | None = None
    if latest_mode == "applied" and bool(latest_revision.get("reparse_applied")):
        authoritative_raw_output = _snapshot_raw_ocr_payload(payload)
        raw_output = None
        edited = payload.get("_edited_ocr")
        if authoritative_raw_output and (
            authoritative_raw_output.get("tables")
            or authoritative_raw_output.get("pages")
            or authoritative_raw_output.get("rows")
        ):
            raw_output = dict(authoritative_raw_output)
        elif isinstance(edited, dict) and isinstance(edited.get("raw_output"), dict):
            raw_output = dict(edited.get("raw_output") or {})
        if isinstance(raw_output, dict) and raw_output:
            preferred_raw_output = dict(raw_output)
    edited = payload.get("_edited_ocr")
    current_latest = edited.get("latest") if isinstance(edited, dict) else None
    latest_revision_id = str(latest_revision.get("revision_id") or "").strip()
    current_revision_id = (
        str(current_latest.get("revision_id") or "").strip()
        if isinstance(current_latest, dict)
        else ""
    )
    current_raw_output = edited.get("raw_output") if isinstance(edited, dict) else None
    raw_output_matches = True
    if isinstance(preferred_raw_output, dict) and preferred_raw_output:
        raw_output_matches = isinstance(current_raw_output, dict) and current_raw_output == preferred_raw_output
    if (
        current_revision_id
        and current_revision_id == latest_revision_id
        and current_latest == latest_revision
        and raw_output_matches
    ):
        return payload, False

    next_payload = dict(payload)
    next_edited = dict(edited) if isinstance(edited, dict) else {}
    raw_output = dict(preferred_raw_output) if isinstance(preferred_raw_output, dict) and preferred_raw_output else next_edited.get("raw_output")
    if not isinstance(raw_output, dict):
        raw_output = _snapshot_raw_ocr_payload(payload)

    revisions = next_edited.get("revisions")
    revision_items = [item for item in revisions if isinstance(item, dict)] if isinstance(revisions, list) else []
    updated_revisions: list[dict[str, Any]] = []
    seen: set[str] = set()
    replaced = False
    for item in revision_items:
        item_revision_id = str(item.get("revision_id") or "").strip()
        if item_revision_id and item_revision_id in seen:
            continue
        if item_revision_id:
            seen.add(item_revision_id)
        if latest_revision_id and item_revision_id == latest_revision_id:
            updated_revisions.append(dict(latest_revision))
            replaced = True
        else:
            updated_revisions.append(dict(item))
    if not replaced:
        updated_revisions.append(dict(latest_revision))
    updated_revisions = sorted(
        updated_revisions,
        key=lambda item: (
            _parse_revision_datetime(item.get("edited_at")) or datetime.min,
            str(item.get("revision_id") or ""),
        ),
    )[-20:]

    next_edited["raw_output"] = raw_output
    next_edited["latest"] = dict(latest_revision)
    next_edited["revisions"] = updated_revisions
    next_payload["_edited_ocr"] = next_edited
    return next_payload, True


def _current_sheet_revision_id_from_artifact(
    *,
    draft_id: object = None,
    fields: object = None,
    header: object = None,
    rows_payload: object = None,
    row_ids: object = None,
) -> str | None:
    normalized_draft_id = str(draft_id or "").strip() or None
    if normalized_draft_id:
        return normalized_draft_id
    has_sheet_artifact = any(
        isinstance(value, list)
        for value in (fields, header, rows_payload, row_ids)
    )
    if not has_sheet_artifact:
        return None
    return f"current:{_sheet_digest(fields=fields, header=header, rows_payload=rows_payload, row_ids=row_ids)}"


def _current_sheet_revision_id_from_payload(payload: dict[str, Any] | None) -> str | None:
    if not isinstance(payload, dict):
        return None
    explicit_revision_id = str(payload.get("current_sheet_revision_id") or "").strip() or None
    if explicit_revision_id:
        return explicit_revision_id
    draft_record = payload.get("draft_record") if isinstance(payload.get("draft_record"), dict) else None
    draft_payload = payload.get("draft_payload") if isinstance(payload.get("draft_payload"), dict) else None
    sheet_payload = (
        draft_payload
        if isinstance(draft_payload, dict)
        else payload.get("draft_sheet_json")
        if isinstance(payload.get("draft_sheet_json"), dict)
        else payload
    )
    if not isinstance(sheet_payload, dict):
        return None
    draft_id = (
        str(payload.get("draft_id") or "").strip()
        or str((draft_record or {}).get("id") or "").strip()
        or str(payload.get("id") or "").strip()
        or None
    )
    return _current_sheet_revision_id_from_artifact(
        draft_id=draft_id,
        fields=sheet_payload.get("fields"),
        header=sheet_payload.get("header"),
        rows_payload=sheet_payload.get("rows"),
        row_ids=sheet_payload.get("row_ids"),
    )


def _lines_timestamp_conflict_detail(
    *,
    current_lines_updated_at: datetime | None,
    expected_lines_updated_at: str | None,
) -> dict[str, Any] | None:
    expected = _normalize_compare_timestamp(expected_lines_updated_at)
    current = _normalize_compare_timestamp(current_lines_updated_at.isoformat() if current_lines_updated_at else None)
    if expected is None and current is None:
        return None
    if expected is not None and current is not None and expected == current:
        return None
    return {
        "error": "stale_lines_conflict",
        "expected_lines_updated_at": expected.isoformat() if isinstance(expected, datetime) else None,
        "current_lines_updated_at": current.isoformat() if isinstance(current, datetime) else None,
    }


def _selection_conflict_detail(
    *,
    field: str,
    current_value: str | None,
    expected_value: str | None,
    desired_value: str | None,
) -> dict[str, Any] | None:
    expected = str(expected_value or "").strip()
    current = str(current_value or "").strip()
    desired = str(desired_value or "").strip()
    if not expected:
        return None
    if current == expected or current == desired:
        return None
    return {
        "error": f"stale_{field}_conflict",
        f"expected_{field}": expected or None,
        f"current_{field}": current or None,
        f"desired_{field}": desired or None,
    }


def _order_context_conflict_detail(
    *,
    order_id: str,
    expected_facility_code: str | None,
    expected_week_code: str | None,
    expected_document_uri: str | None,
    expected_lines_updated_at: datetime | None,
) -> dict[str, Any] | None:
    with session_scope() as session:
        order = session.get(Order, order_id)
        if not order:
            return {"error": "order_not_found"}
        mismatches: list[str] = []
        current_facility = str(order.facility_code or "").strip() or None
        current_week = str(order.week_code or "").strip() or None
        current_document = str(order.document_uri or "").strip() or None
        current_lines_updated_at = _normalize_compare_timestamp(
            order.lines_updated_at.isoformat() if order.lines_updated_at else None
        )
        expected_lines_normalized = _normalize_compare_timestamp(
            expected_lines_updated_at.isoformat() if isinstance(expected_lines_updated_at, datetime) else None
        )
        if str(expected_facility_code or "").strip() != str(current_facility or "").strip():
            mismatches.append("facility")
        if str(expected_week_code or "").strip() != str(current_week or "").strip():
            mismatches.append("week")
        if str(expected_document_uri or "").strip() != str(current_document or "").strip():
            mismatches.append("document")
        if expected_lines_normalized != current_lines_updated_at:
            mismatches.append("lines")
        if not mismatches:
            return None
        return {
            "error": "stale_order_context",
            "mismatches": mismatches,
            "current_facility": current_facility,
            "current_week": current_week,
            "current_document": current_document,
            "current_lines_updated_at": (
                current_lines_updated_at.isoformat() if isinstance(current_lines_updated_at, datetime) else None
            ),
        }
