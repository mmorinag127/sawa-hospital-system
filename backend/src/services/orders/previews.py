"""OCR output, previews, rendered pages, and grid metadata."""

from typing import Any, Optional
from copy import deepcopy
from urllib.parse import urlparse
from loguru import logger
from src.db import session_scope
from src.models.order import Order
from src.services import config_service
from src.services import (
    evidence_manifest_service,
    ocr_evidence_service,
    hakodate_assignment_service,
)
from src.services.storage_service import load_bytes_from_uri
from src.services.storage_service import generate_signed_url_from_uri, sign_published_figure_references
from src.services.grid_detector import GridDetectionResult, detect_table_grid, detect_table_grid_image
from src.services.ocr_job_service import (
    get_recorded_order_job,
    get_job_request_mode,
    describe_job_state as describe_ocr_job_state,
)
from src.services.recorded_hospital_job_status import _recorded_hospital_job_status
from src.services.workflow_attempt_guard_service import (
    capture_selected_pdf_receipt,
    snapshots_equal,
)
from .geometry import _authored_geometry_page
from .hakodate import (
    _hakodate_overlay_fingerprint,
    _hakodate_version_matches_current,
    _payload_has_current_hakodate_canonical_pipeline,
    _payload_has_hakodate_output_content,
    _payload_has_hakodate_target_cells,
    _validate_selected_hakodate_artifacts,
)
from .hakodate_assignment import build_order_hakodate_assignment
from .menu_position import LegacyOcrEvidenceFallbackDisabledError
from .order_config import _read_order_authored_facility_config, _resolve_order_fax_template
from .pipeline_payload import (
    _annotate_payload_with_template_field_schema,
    _job_is_pending,
    _ocr_evidence_missing_artifacts,
    _output_is_pending,
    _payload_has_first_pass_ocr_content,
    _payload_has_page_artifacts,
)
from .primitives import _normalize_debug_timestamp, _restore_payload_raw_ocr_surface
from .runtime import _capture_selected_order_config, _capture_synchronous_cache_write_input
from .sheet_cells import _collect_structured_tables_from_payload, _sanitize_payload_table_raw
from .workflow import _augment_payload_with_candidate_resolution


def _load_active_ocr_payload(order_id: str) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    from src.services.recognition_acceptance_service import payload_for_evidence
    active_evidence = ocr_evidence_service.get_selected_evidence_run(order_id, require_selectable=False)
    if isinstance(active_evidence, dict) and active_evidence.get("selectable") is False:
        return None, active_evidence
    payload = payload_for_evidence(active_evidence) if isinstance(active_evidence, dict) else None
    if not isinstance(payload, dict):
        return None, active_evidence
    template = _resolve_order_fax_template(order_id)
    prepared_payload = evidence_manifest_service.ensure_evidence_manifest(dict(payload))
    if template is None:
        raise ValueError("authored_fax_template_unresolved")
    prepared_payload = _restore_payload_raw_ocr_surface(
        prepared_payload,
        strip_legacy_surface=True,
    )
    prepared_payload = _annotate_payload_with_template_field_schema(prepared_payload, template)
    prepared_payload = _augment_payload_with_candidate_resolution(order_id, prepared_payload)
    if not isinstance(prepared_payload, dict):
        return None, active_evidence
    return evidence_manifest_service.ensure_evidence_manifest(dict(prepared_payload)), active_evidence


def get_cached_hakodate_assignment_preview(order_id: str, *, captured_input: dict | None = None) -> Optional[dict[str, Any]]:
    try:
        assignment, assignment_error = build_order_hakodate_assignment(
            order_id,
            strategy="hakodate",
            allow_artifact_repair=False,
            synchronous_write_input=captured_input,
        )
        if isinstance(assignment, dict) and not assignment_error:
            return assignment
    except ValueError:
        return None
    return None


def _load_latest_hakodate_overlay_source(
    order_id: str,
    *, captured_input: dict | None = None,
) -> tuple[dict[str, Any], str | None, bool]:
    from src.services.recognition_acceptance_service import payload_for_evidence
    try:
        captured_input = captured_input if captured_input is not None else _capture_synchronous_cache_write_input(order_id)
    except ocr_evidence_service.SelectedEvidenceRejected:
        raise
    except ValueError:
        return {}, None, False
    if captured_input is None:
        return {}, None, False
    latest_evidence = captured_input["evidence"]
    try:
        _validate_selected_hakodate_artifacts(latest_evidence, captured_input)
    except ValueError as exc:
        raise ocr_evidence_service.SelectedEvidenceRejected(str(exc)) from exc
    latest_payload = payload_for_evidence(latest_evidence) if isinstance(latest_evidence, dict) else None
    if (
        isinstance(latest_payload, dict)
        and _payload_has_current_hakodate_canonical_pipeline(latest_payload)
        and _payload_has_hakodate_target_cells(latest_payload)
    ):
        return (
            evidence_manifest_service.ensure_evidence_manifest(dict(latest_payload)),
            str(latest_evidence.get("id") or "").strip() or None,
            True,
        )
    return {}, None, False


def get_hakodate_pipeline_job_status(order_id: str) -> dict[str, Any]:
    normalized_order_id = str(order_id or "").strip()
    try:
        job = get_recorded_order_job(normalized_order_id) if normalized_order_id else None
    except ValueError as exc:
        return {**describe_ocr_job_state(None), "status": "blocked", "blockers": [str(exc)], "job_status": None}
    if not isinstance(job, dict):
        return {**describe_ocr_job_state(None), "job_status": None}
    request_mode = get_job_request_mode(job)
    state = describe_ocr_job_state(job)
    metrics = job.get("metrics")
    metrics = metrics if isinstance(metrics, dict) else {}
    return {
        **state,
        "job_status": _recorded_hospital_job_status(job, state),
        "request_mode": request_mode or None,
        "processing_stage": str(metrics.get("processing_stage") or "").strip() or None,
        "result_state": str(metrics.get("result_state") or "").strip() or None,
        "error": (
            str(metrics.get("error") or "").strip()
            or str(job.get("error_message") or "").strip()
            or None
        ),
        "output_reference": str(job.get("output_reference") or "").strip() or None,
    }


def get_cached_hakodate_overlay_preview(order_id: str) -> dict[str, Any]:
    job_status = get_hakodate_pipeline_job_status(order_id)
    try:
        captured_input = _capture_synchronous_cache_write_input(order_id)
        if captured_input is None:
            raise ValueError("synchronous_input_missing")
    except ValueError as exc:
        return {"status": "blocked", "blockers": [str(exc)], "overlay_url": None, "overlay_uri": None, "assignment": None, "job_status": job_status}
    try:
        overlay_payload, evidence_run_id, has_latest_hakodate_evidence = _load_latest_hakodate_overlay_source(order_id, captured_input=captured_input)
    except ocr_evidence_service.SelectedEvidenceRejected as exc:
        return {"status": "blocked", "blockers": [str(exc)], "overlay_url": None, "overlay_uri": None, "assignment": None, "job_status": job_status}
    if not isinstance(overlay_payload, dict):
        return {
            "status": "blocked",
            "blockers": ["hakodate_overlay_artifact_missing"],
            "message": _describe_hakodate_overlay_blocker("hakodate_overlay_artifact_missing"),
            "overlay_url": None,
            "overlay_uri": None,
            "assignment": None,
            "source_evidence_run_id": evidence_run_id,
            "job_status": job_status,
        }
    overlay = overlay_payload.get("hakodate_overlay")
    if not isinstance(overlay, dict):
        return {
            "status": "blocked",
            "blockers": ["hakodate_overlay_artifact_missing"],
            "message": _describe_hakodate_overlay_blocker("hakodate_overlay_artifact_missing"),
            "overlay_url": None,
            "overlay_uri": None,
            "assignment": get_cached_hakodate_assignment_preview(order_id, captured_input=captured_input),
            "source_evidence_run_id": evidence_run_id,
            "latest_hakodate_evidence": has_latest_hakodate_evidence,
            "job_status": job_status,
        }
    overlay_producer = str(overlay.get("producer") or "").strip()
    overlay_uri = str(overlay.get("uri") or "").strip()
    overlay_fingerprint = str(overlay.get("fingerprint") or "").strip()
    overlay_version = str(overlay.get("version") or "").strip()
    if (
        overlay_producer != "hakodate_best_method_pipeline"
        or not _hakodate_version_matches_current(
            overlay_version,
        )
    ):
        return {
            "status": "blocked",
            "blockers": ["hakodate_overlay_render_unavailable"],
            "message": _describe_hakodate_overlay_blocker("hakodate_overlay_render_unavailable"),
            "overlay_url": None,
            "overlay_uri": overlay_uri or None,
            "assignment": None,
            "source_evidence_run_id": evidence_run_id,
            "latest_hakodate_evidence": has_latest_hakodate_evidence,
            "job_status": job_status,
        }
    if not overlay_uri or not overlay_fingerprint:
        return {
            "status": "blocked",
            "blockers": ["hakodate_overlay_artifact_missing"],
            "message": _describe_hakodate_overlay_blocker("hakodate_overlay_artifact_missing"),
            "overlay_url": None,
            "overlay_uri": overlay_uri or None,
            "assignment": get_cached_hakodate_assignment_preview(order_id, captured_input=captured_input),
            "source_evidence_run_id": evidence_run_id,
            "latest_hakodate_evidence": has_latest_hakodate_evidence,
            "job_status": job_status,
        }
    assignment = get_cached_hakodate_assignment_preview(order_id, captured_input=captured_input)
    if not isinstance(assignment, dict):
        return {
            "status": "blocked",
            "blockers": ["hakodate_assignment_preview_missing"],
            "message": _describe_hakodate_overlay_blocker("hakodate_assignment_unavailable"),
            "overlay_url": None,
            "overlay_uri": overlay_uri,
            "assignment": None,
            "source_evidence_run_id": evidence_run_id,
            "latest_hakodate_evidence": has_latest_hakodate_evidence,
            "job_status": job_status,
        }
    overlay_url = _signed_url_from_uri(overlay_uri)
    if not overlay_url:
        return {
            "status": "blocked",
            "blockers": ["hakodate_overlay_render_unavailable"],
            "message": _describe_hakodate_overlay_blocker("hakodate_overlay_render_unavailable"),
            "overlay_url": None,
            "overlay_uri": overlay_uri,
            "assignment": assignment,
            "source_evidence_run_id": evidence_run_id,
            "latest_hakodate_evidence": has_latest_hakodate_evidence,
            "job_status": job_status,
        }
    try:
        current_authority = _capture_synchronous_cache_write_input(order_id)
        if current_authority is None or any(not snapshots_equal(captured_input.get(key), value) for key, value in current_authority.items()):
            raise ValueError("synchronous_input_conflict")
    except ValueError as exc:
        return {"status": "blocked", "blockers": [str(exc)], "overlay_url": None, "overlay_uri": overlay_uri, "assignment": None, "source_evidence_run_id": evidence_run_id, "job_status": job_status}
    return {
        "status": "ready",
        "blockers": list(assignment.get("blockers") or []),
        "message": "",
        "overlay_uri": overlay_uri,
        "overlay_url": overlay_url,
        "assignment": assignment,
        "source_evidence_run_id": evidence_run_id,
        "latest_hakodate_evidence": has_latest_hakodate_evidence,
        "job_status": job_status,
    }


def get_hakodate_overlay_preview(order_id: str) -> dict[str, Any]:
    with session_scope() as session:
        order = session.get(Order, order_id)
        if not order:
            return {
                "status": "blocked",
                "blockers": ["order_not_found"],
                "message": "order not found",
                "overlay_url": None,
                "overlay_uri": None,
                "assignment": None,
            }
        document_uri = str(order.document_uri or "").strip() or None
    return _build_hakodate_overlay_preview(
        order_id=order_id,
        document_uri=document_uri,
    )


def _signed_url_from_uri(uri: str | None) -> str | None:
    if not uri or not isinstance(uri, str):
        return None
    parsed = urlparse(uri)
    if parsed.scheme != "gs":
        return uri
    try:
        return generate_signed_url_from_uri(uri)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Signed URL generation failed", uri=uri, error=str(exc))
        raise ValueError("storage_signed_url_failed") from exc


def _attach_facility_candidates(parsed: dict) -> dict:
    if not isinstance(parsed, dict):
        return parsed
    candidate_texts: list[str] = []
    table_raw = parsed.get("table_raw")
    if isinstance(table_raw, str) and table_raw.strip():
        candidate_texts.append(table_raw)
    pages = parsed.get("pages")
    if isinstance(pages, list):
        for page in pages:
            if not isinstance(page, dict):
                continue
            markdown_text = page.get("markdown_text")
            if isinstance(markdown_text, str) and markdown_text.strip():
                candidate_texts.append(markdown_text)
    if not candidate_texts:
        return parsed
    candidates = config_service.match_facility_candidates("\n".join(candidate_texts))
    if not candidates:
        return parsed
    enriched = dict(parsed)
    enriched["facility_candidates"] = candidates
    return enriched


def _sync_reparse_debug_from_job_metrics(
    parsed: dict[str, Any],
    job: dict[str, Any] | None,
) -> tuple[dict[str, Any], bool]:
    if not isinstance(parsed, dict) or not isinstance(job, dict):
        return parsed, False
    metrics = job.get("metrics")
    if not isinstance(metrics, dict):
        return parsed, False
    if not any(
        key in metrics
        for key in (
            "before_count",
            "after_count",
            "changed",
            "requested_provider",
            "llm_assist",
            "processing_stage",
            "result_state",
            "confirmed_lines_retained",
        )
    ):
        return parsed, False

    provider_raw = metrics.get("provider") or metrics.get("requested_provider")
    provider = str(provider_raw or "").strip()
    if not provider:
        return parsed, False
    job_status = str(job.get("status") or "").strip().lower()

    debug = parsed.get("_reparse_debug")
    next_debug = dict(debug) if isinstance(debug, dict) else {}
    changed = False

    def _set_value(key: str, value: object) -> None:
        nonlocal changed
        if next_debug.get(key) != value:
            next_debug[key] = value
            changed = True

    updated_at = _normalize_debug_timestamp(job.get("updated_at"))
    if updated_at:
        _set_value("updated_at", updated_at)
    _set_value("provider", provider)

    requested_provider = metrics.get("requested_provider")
    if isinstance(requested_provider, str) and requested_provider.strip():
        _set_value("requested_provider", requested_provider.strip())
    if isinstance(metrics.get("llm_assist"), bool):
        _set_value("llm_assist", bool(metrics.get("llm_assist")))
    if isinstance(metrics.get("changed"), bool):
        _set_value("changed", bool(metrics.get("changed")))
    if isinstance(metrics.get("pdf_variant_used"), str) and metrics.get("pdf_variant_used").strip():
        _set_value("pdf_variant_used", metrics.get("pdf_variant_used").strip())
    if isinstance(metrics.get("pdf_variant_fallback_reason"), str):
        normalized_pdf_variant_reason = metrics.get("pdf_variant_fallback_reason").strip() or None
        _set_value("pdf_variant_fallback_reason", normalized_pdf_variant_reason)
    if isinstance(metrics.get("finish_reason"), str) and metrics.get("finish_reason").strip():
        _set_value("finish_reason", metrics.get("finish_reason").strip())
    if isinstance(metrics.get("truncated_output"), bool):
        _set_value("truncated_output", bool(metrics.get("truncated_output")))
    if isinstance(metrics.get("rows_replaced_with_pipeline"), bool):
        _set_value("rows_replaced_with_pipeline", bool(metrics.get("rows_replaced_with_pipeline")))
    if isinstance(metrics.get("processing_stage"), str):
        normalized_stage = metrics.get("processing_stage").strip().lower() or None
        _set_value("processing_stage", normalized_stage)
    if isinstance(metrics.get("result_state"), str):
        normalized_result_state = metrics.get("result_state").strip().lower() or None
        _set_value("result_state", normalized_result_state)
    if isinstance(metrics.get("confirmed_lines_retained"), bool):
        _set_value("confirmed_lines_retained", bool(metrics.get("confirmed_lines_retained")))
    if isinstance(metrics.get("error"), str):
        normalized_error = metrics.get("error").strip() or None
        _set_value("error", normalized_error)
    elif job_status in {"done", "success"} and next_debug.get("error") not in {None, ""}:
        _set_value("error", None)
    reject_reasons = metrics.get("reject_reasons")
    if isinstance(reject_reasons, list):
        normalized_reasons = [str(item).strip() for item in reject_reasons if str(item).strip()]
        _set_value("reject_reasons", normalized_reasons[:20])
    elif job_status in {"done", "success"} and "reject_reasons" in next_debug:
        _set_value("reject_reasons", [])
    validation_detail = metrics.get("validation_detail")
    if "validation_detail" in metrics:
        normalized_validation_detail = validation_detail if isinstance(validation_detail, dict) else {}
        _set_value("validation_detail", normalized_validation_detail)
    elif job_status in {"done", "success"} and "validation_detail" in next_debug:
        _set_value("validation_detail", {})
    warning_reasons = metrics.get("warning_reasons")
    if isinstance(warning_reasons, list):
        normalized_warning_reasons = [str(item).strip() for item in warning_reasons if str(item).strip()]
        _set_value("warning_reasons", normalized_warning_reasons[:20])
    elif job_status in {"done", "success"} and "warning_reasons" in next_debug:
        _set_value("warning_reasons", [])
    warning_detail = metrics.get("warning_detail")
    if "warning_detail" in metrics:
        normalized_warning_detail = warning_detail if isinstance(warning_detail, dict) else {}
        _set_value("warning_detail", normalized_warning_detail)
    elif job_status in {"done", "success"} and "warning_detail" in next_debug:
        _set_value("warning_detail", {})
    llm_quantity_only_merge = metrics.get("llm_quantity_only_merge")
    if isinstance(llm_quantity_only_merge, dict) and llm_quantity_only_merge:
        _set_value("llm_quantity_only_merge", llm_quantity_only_merge)

    for key in ("row_count", "line_count", "before_count", "after_count"):
        value = metrics.get(key)
        if isinstance(value, (int, float)):
            _set_value(key, int(value))

    if not changed:
        return parsed, False

    enriched = dict(parsed)
    enriched["_reparse_debug"] = next_debug
    return enriched, True


def get_ocr_output(
    order_id: str,
    *,
    persist_cache: bool = False,
    include_legacy_edits: bool = True,
    allow_job_reconcile: bool = False,
):
    if allow_job_reconcile:
        raise LegacyOcrEvidenceFallbackDisabledError(
            "read-time OCR job reconciliation is disabled; use worker or explicit command recovery"
        )
    with session_scope() as session:
        order = session.get(Order, order_id)
        if not order:
            return None, "order_not_found"
        facility_id = str(order.facility_code or "").strip() or None
    active_evidence_payload = None
    active_evidence_run = None
    active_evidence_payload, active_evidence_run = _load_active_ocr_payload(order_id)
    job_binding_error = None
    try:
        job = get_recorded_order_job(order_id)
    except ValueError as exc:
        job, job_binding_error = None, str(exc)
    if _job_is_pending(job):
        return None, "ocr_output_pending"
    facility_template = _resolve_order_fax_template(order_id)
    active_evidence_payload = _annotate_payload_with_template_field_schema(
        active_evidence_payload,
        facility_template,
    )
    parsed = None
    order_job_pending = _job_is_pending(job)
    if (
        _payload_has_first_pass_ocr_content(active_evidence_payload)
        or _payload_has_hakodate_output_content(active_evidence_payload, order_id=order_id)
    ):
        parsed = active_evidence_payload
    if parsed is None:
        if job_binding_error:
            return None, job_binding_error
        if isinstance(active_evidence_run, dict):
            return None, "ocr_evidence_recovery_required"
        active_job = job
        if not active_job:
            return None, "ocr_job_not_found"
        if order_job_pending:
            return None, "ocr_output_pending"
        if _job_is_pending(active_job):
            return None, "ocr_output_pending"
        if active_job.get("output_reference"):
            return None, "ocr_evidence_recovery_required"
        return None, "ocr_output_not_found"
    if isinstance(parsed, dict):
        parsed = _sanitize_payload_table_raw(parsed)
        parsed = evidence_manifest_service.ensure_evidence_manifest(parsed)
        parsed = _restore_payload_raw_ocr_surface(
            parsed,
            strip_legacy_surface=not include_legacy_edits,
        )
    if isinstance(parsed, dict):
        parsed = _restore_payload_raw_ocr_surface(
            parsed,
            strip_legacy_surface=not include_legacy_edits,
        )
    metrics_job = job
    execution = active_evidence_payload.get("_ocr_execution") if isinstance(active_evidence_payload, dict) else None
    if isinstance(metrics_job, dict):
        metrics = metrics_job.get("metrics") or {}
        capture = metrics.get("nonworkflow_execution") or {}
        if (not isinstance(execution, dict) or execution.get("job_id") != metrics_job.get("id")
                or execution.get("workflow_attempt_id") != metrics.get("workflow_attempt_id")
                or (metrics.get("workflow_attempt_id") is None
                    and execution.get("nonworkflow_execution_id") != capture.get("execution_id"))):
            metrics_job = None
    if isinstance(parsed, dict):
        parsed, synced = _sync_reparse_debug_from_job_metrics(parsed, metrics_job)
    parsed = evidence_manifest_service.ensure_evidence_manifest(parsed)
    parsed = _attach_facility_candidates(parsed)
    output_template = facility_template if isinstance(facility_template, dict) else None
    if isinstance(parsed, dict) and isinstance(output_template, dict):
        parsed = _annotate_payload_with_template_field_schema(parsed, output_template)
    if isinstance(parsed, dict) and job_binding_error:
        parsed["ocr_job_binding_error"] = job_binding_error
    return parsed, None


def _get_ocr_output_without_legacy_edits(
    order_id: str,
    *,
    persist_cache: bool = False,
):
    try:
        return get_ocr_output(
            order_id,
            persist_cache=persist_cache,
            include_legacy_edits=False,
        )
    except TypeError as exc:
        message = str(exc)
        if "unexpected keyword argument 'include_legacy_edits'" in message:
            try:
                return get_ocr_output(order_id, persist_cache=persist_cache)
            except TypeError as inner_exc:
                inner_message = str(inner_exc)
                if "unexpected keyword argument 'persist_cache'" in inner_message:
                    return get_ocr_output(order_id)
                raise
        raise


def _compact_ocr_preview_tables_for_page(
    page_payload: dict[str, Any],
    payload: dict[str, Any] | None,
) -> list[dict[str, Any]]:
    candidate_tables: list[dict[str, Any]] = []
    raw_tables = page_payload.get("tables")
    if isinstance(raw_tables, list):
        candidate_tables.extend(table for table in raw_tables if isinstance(table, dict))

    if not candidate_tables and isinstance(payload, dict):
        try:
            page_index = int(page_payload.get("page_index") or -1)
        except Exception:
            page_index = -1
        if page_index >= 0:
            for table_payload in _collect_structured_tables_from_payload(payload):
                if not isinstance(table_payload, dict):
                    continue
                try:
                    table_page_index = int(table_payload.get("page_index") or -1)
                except Exception:
                    table_page_index = -1
                if table_page_index == page_index:
                    candidate_tables.append(table_payload)

    compact_tables: list[dict[str, Any]] = []
    seen: set[tuple[str, int]] = set()
    for table_payload in candidate_tables:
        table_id = str(table_payload.get("table_id") or "").strip()
        try:
            table_page_index = int(table_payload.get("page_index") or -1)
        except Exception:
            table_page_index = -1
        dedupe_key = (table_id, table_page_index)
        if table_id and dedupe_key in seen:
            continue
        if table_id:
            seen.add(dedupe_key)
        rows = table_payload.get("rows")
        if not isinstance(rows, list):
            continue
        compact_rows = [list(row) for row in rows[:80] if isinstance(row, list)]
        if len(compact_rows) < 2:
            continue
        compact_tables.append(
            {
                "table_id": table_id or None,
                "page_index": table_payload.get("page_index"),
                "row_count": table_payload.get("row_count"),
                "col_count": table_payload.get("col_count"),
                "rows": compact_rows,
            }
        )
        if len(compact_tables) >= 2:
            break
    return compact_tables


def _describe_hakodate_overlay_blocker(code: object) -> str:
    normalized = str(code or "").strip()
    labels = {
        "hakodate_target_cell_map_missing": "Hakodate target cell map がありません。",
        "hakodate_ocr_evidence_missing": "Hakodate OCR quantity evidence がありません。",
        "hakodate_assignment_unavailable": "Hakodate assignment を生成できませんでした。",
        "hakodate_overlay_render_unavailable": "Hakodate overlay の描画に失敗しました。",
        "template_unresolved": "Hakodate template を解決できませんでした。",
        "facility_missing": "施設設定がないため Hakodate overlay を作れません。",
        "facility_not_found": "施設設定を取得できないため Hakodate overlay を作れません。",
    }
    return labels.get(normalized, normalized or "Hakodate overlay blocker")


def _compact_hakodate_assignment_for_client(assignment: object) -> dict[str, Any] | None:
    if not isinstance(assignment, dict):
        return None
    def _compact_metadata(value: object) -> dict[str, Any]:
        metadata = value if isinstance(value, dict) else {}
        if isinstance(metadata.get("metadata"), dict):
            metadata = metadata["metadata"]
        stats = metadata.get("recognizer_ink_stats") if isinstance(metadata.get("recognizer_ink_stats"), dict) else {}
        truth = metadata.get("truth") if isinstance(metadata.get("truth"), dict) else {}
        compact_truth: dict[str, Any] = {}
        for key in ("row_index", "field"):
            if key in truth:
                compact_truth[key] = truth.get(key)
        compact: dict[str, Any] = {}
        for key in (
            "field_label",
            "ocr_candidate",
            "recognizer_candidate",
            "recognizer_candidate_accepted",
            "source",
        ):
            if key in metadata:
                compact[key] = metadata.get(key)
        compact_stats = {
            key: stats.get(key)
            for key in ("ink_area", "kept_component_count")
            if key in stats
        }
        if compact_stats:
            compact["recognizer_ink_stats"] = compact_stats
        if compact_truth:
            compact["truth"] = compact_truth
        return compact

    def _compact_target_cell(item: object) -> dict[str, Any] | None:
        if not isinstance(item, dict):
            return None
        compact = {
            key: item.get(key)
            for key in (
                "target_cell_id",
                "region_id",
                "sheet_cell",
                "worksheet_row",
                "worksheet_col",
                "semantic_field",
                "field",
                "bbox",
                "center",
                "source",
            )
            if key in item
        }
        metadata = _compact_metadata(item.get("metadata"))
        if metadata:
            compact["metadata"] = metadata
        return compact

    def _compact_assignment_item(item: object) -> dict[str, Any] | None:
        if not isinstance(item, dict):
            return None
        return {
            key: item.get(key)
            for key in (
                "target_cell_id",
                "sheet_cell",
                "worksheet_row",
                "worksheet_col",
                "semantic_field",
                "assigned_value",
                "value_normalized",
                "value_text",
                "assignment_confidence",
                "assignment_state",
            )
            if key in item
        }

    def _compact_sheet_cell(item: object) -> dict[str, Any] | None:
        if not isinstance(item, dict):
            return None
        return {
            key: item.get(key)
            for key in (
                "sheet_cell",
                "worksheet_row",
                "worksheet_col",
                "semantic_field",
                "value_text",
                "value_normalized",
                "assignment_state",
                "assignment_confidence",
                "target_cell_id",
            )
            if key in item
        }

    sheet_output = assignment.get("sheet_output") if isinstance(assignment.get("sheet_output"), dict) else {}
    compact_sheet_output = {
        "blockers": list(sheet_output.get("blockers") or []),
        "warnings": list(sheet_output.get("warnings") or []),
    }
    cells = sheet_output.get("cells")
    if isinstance(cells, dict):
        compact_sheet_output["cells"] = {
            str(key): compact
            for key, value in cells.items()
            if (compact := _compact_sheet_cell(value)) is not None
        }
    target_cells = [
        compact
        for item in list(assignment.get("target_cells") or [])
        if (compact := _compact_target_cell(item)) is not None
    ]
    assignments = [
        compact
        for item in list(assignment.get("assignments") or [])
        if (compact := _compact_assignment_item(item)) is not None
    ]
    return {
        "status": assignment.get("status"),
        "strategy": assignment.get("strategy"),
        "quantity_assignment_strategy": assignment.get("quantity_assignment_strategy"),
        "blockers": list(assignment.get("blockers") or []),
        "warnings": list(assignment.get("warnings") or []),
        "metrics": assignment.get("metrics") if isinstance(assignment.get("metrics"), dict) else {},
        "target_cells": target_cells,
        "assignments": assignments,
        "sheet_output": compact_sheet_output,
    }


def _cache_hakodate_assignment_preview(
    *,
    order_id: str,
    cached_payload: object,
    fingerprint: str,
    assignment: object,
) -> dict[str, Any] | None:
    compact = _compact_hakodate_assignment_for_client(assignment)
    return compact


def _build_hakodate_overlay_preview(
    *,
    order_id: str,
    document_uri: str | None,
) -> dict[str, Any]:
    job_status = get_hakodate_pipeline_job_status(order_id)
    try:
        captured_input = _capture_synchronous_cache_write_input(order_id)
    except ValueError as exc:
        return {"status": "blocked", "blockers": [str(exc)], "overlay_url": None, "job_status": job_status}
    if captured_input is None:
        return {"status": "blocked", "blockers": ["synchronous_input_missing"], "overlay_url": None, "job_status": job_status}
    try:
        cached_payload, evidence_run_id, has_latest_hakodate_evidence = _load_latest_hakodate_overlay_source(order_id, captured_input=captured_input)
    except ocr_evidence_service.SelectedEvidenceRejected as exc:
        return {"status": "blocked", "blockers": [str(exc)], "overlay_url": None, "job_status": job_status}
    if not has_latest_hakodate_evidence:
        return {"status": "blocked", "blockers": ["hakodate_selected_evidence_invalid"], "overlay_url": None, "job_status": job_status}
    assignment, assignment_error = build_order_hakodate_assignment(
        order_id,
        strategy="hakodate",
        allow_artifact_repair=False,
        synchronous_write_input=captured_input,
    )
    if assignment_error:
        blockers = [assignment_error]
        return {
            "status": "blocked",
            "blockers": blockers,
            "message": " / ".join(_describe_hakodate_overlay_blocker(item) for item in blockers),
            "overlay_url": None,
            "job_status": job_status,
        }
    if not isinstance(assignment, dict):
        blockers = ["hakodate_assignment_unavailable"]
        return {
            "status": "blocked",
            "blockers": blockers,
            "message": " / ".join(_describe_hakodate_overlay_blocker(item) for item in blockers),
            "overlay_url": None,
            "job_status": job_status,
        }

    target_cells = assignment.get("target_cells") if isinstance(assignment.get("target_cells"), list) else []
    evidence_records = assignment.get("evidence_records") if isinstance(assignment.get("evidence_records"), list) else []
    required_blockers: list[str] = []
    if not target_cells:
        required_blockers.append("hakodate_target_cell_map_missing")
    if not evidence_records:
        required_blockers.append("hakodate_ocr_evidence_missing")
    if required_blockers:
        return {
            "status": "blocked",
            "blockers": required_blockers,
            "message": " / ".join(_describe_hakodate_overlay_blocker(item) for item in required_blockers),
            "overlay_url": None,
            "assignment": _compact_hakodate_assignment_for_client(assignment),
            "job_status": job_status,
        }

    overlay_fingerprint = _hakodate_overlay_fingerprint(
        target_cells=[
            item
            for item in target_cells
            if isinstance(item, dict)
        ],
        assignments=[
            item
            for item in (assignment.get("assignments") if isinstance(assignment.get("assignments"), list) else [])
            if isinstance(item, dict)
        ],
    )
    refreshed_payload, refreshed_evidence_run_id, refreshed_has_latest_hakodate_evidence = cached_payload, evidence_run_id, has_latest_hakodate_evidence
    refreshed_overlay = (
        refreshed_payload.get("hakodate_overlay")
        if isinstance(refreshed_payload, dict) and isinstance(refreshed_payload.get("hakodate_overlay"), dict)
        else None
    )
    refreshed_overlay_uri = str((refreshed_overlay or {}).get("uri") or "").strip()
    refreshed_overlay_producer = str((refreshed_overlay or {}).get("producer") or "").strip()
    refreshed_overlay_fingerprint = str((refreshed_overlay or {}).get("fingerprint") or "").strip()
    refreshed_overlay_version = str((refreshed_overlay or {}).get("version") or "").strip()
    if (
        refreshed_overlay_uri
        and refreshed_overlay_fingerprint == overlay_fingerprint
        and refreshed_overlay_producer == "hakodate_best_method_pipeline"
        and _hakodate_version_matches_current(
            refreshed_overlay_version,
        )
    ):
        refreshed_overlay_url = _signed_url_from_uri(refreshed_overlay_uri)
        if refreshed_overlay_url:
            compact_assignment = _cache_hakodate_assignment_preview(
                order_id=order_id,
                cached_payload=refreshed_payload,
                fingerprint=overlay_fingerprint,
                assignment=assignment,
            )
            return {
                "status": "ready",
                "blockers": list(assignment.get("blockers") or []),
                "message": "",
                "overlay_uri": refreshed_overlay_uri,
                "overlay_url": refreshed_overlay_url,
                "assignment": compact_assignment,
                "source_evidence_run_id": refreshed_evidence_run_id,
                "latest_hakodate_evidence": refreshed_has_latest_hakodate_evidence,
                "job_status": job_status,
            }
    blockers = ["hakodate_overlay_artifact_missing"]
    return {
        "status": "blocked",
        "blockers": blockers,
        "message": " / ".join(_describe_hakodate_overlay_blocker(item) for item in blockers),
        "overlay_url": None,
        "assignment": _compact_hakodate_assignment_for_client(assignment),
        "source_evidence_run_id": evidence_run_id,
        "latest_hakodate_evidence": has_latest_hakodate_evidence,
        "job_status": job_status,
    }


def get_ocr_pages(
    order_id: str,
    *,
    preview_only: bool = False,
    quantity_assignment_strategy: str | None = None,
):
    with session_scope() as session:
        order = session.get(Order, order_id)
        if not order:
            return None, "order_not_found"
        message_id = order.message_id
        facility_id = order.facility_code
        document_uri = order.document_uri
        raw_document_id = order.current_document_id
    if not facility_id:
        return None, "facility_unresolved"
    try:
        facility_config = _read_order_authored_facility_config(order_id, facility_id)
        facility_template = facility_config["fax_template"]
    except ValueError as exc:
        return None, str(exc)
    active_evidence_payload = None
    active_evidence_run = None
    active_evidence_payload, active_evidence_run = _load_active_ocr_payload(order_id)
    active_evidence_payload = _annotate_payload_with_template_field_schema(
        active_evidence_payload,
        facility_template,
    )
    job_binding_error = None
    try:
        job = get_recorded_order_job(order_id)
    except ValueError as exc:
        job, job_binding_error = None, str(exc)
    parsed = None
    parsed_source = ""
    order_job_pending = _job_is_pending(job)
    if (_payload_has_page_artifacts(active_evidence_payload)
            or _payload_has_hakodate_output_content(active_evidence_payload, order_id=order_id)):
        parsed = active_evidence_payload
        parsed_source = "active_evidence"
    elif order_job_pending:
        return None, "ocr_output_pending"
    elif job and job.get("output_reference"):
        return None, "ocr_evidence_recovery_required"
    else:
        parsed = None
        parsed_source = "missing"
    if parsed is None:
        if job_binding_error:
            return None, job_binding_error
        if order_job_pending:
            return None, "ocr_output_pending"
        if isinstance(active_evidence_run, dict):
            return None, "ocr_evidence_recovery_required"
        if job and _job_is_pending(job):
            return None, "ocr_output_pending"
        if not document_uri:
            if not job:
                return None, "ocr_job_not_found"
            if job.get("output_reference"):
                return None, "ocr_evidence_recovery_required"
            return None, "ocr_output_not_found"
        if job and job.get("output_reference"):
            return None, "ocr_evidence_recovery_required"
        return None, "ocr_output_not_found"
    if isinstance(parsed, dict) and not _output_is_pending(parsed):
        parsed = evidence_manifest_service.ensure_evidence_manifest(parsed)
    pages_payload = parsed.get("pages")
    pages: list[dict[str, object]] = []
    if isinstance(pages_payload, list):
        for page in pages_payload:
            if not isinstance(page, dict):
                continue
            markdown_text = None
            markdown_uri = page.get("markdown_uri")
            compact_tables = _compact_ocr_preview_tables_for_page(page, parsed if isinstance(parsed, dict) else None)
            if isinstance(markdown_uri, str) and not preview_only:
                try:
                    markdown_text = load_bytes_from_uri(markdown_uri).decode("utf-8")
                except Exception:  # noqa: BLE001
                    markdown_text = None
            ocr_overlay_uri = page.get("ocr_overlay_uri")
            layout_overlay_uri = page.get("layout_overlay_uri")
            figure_uris = page.get("figure_uris") if isinstance(page.get("figure_uris"), list) else []
            signed_ocr_overlay_url = _signed_url_from_uri(ocr_overlay_uri)
            signed_layout_overlay_url = (
                None
                if preview_only
                else _signed_url_from_uri(layout_overlay_uri)
            )
            figure_urls = [] if preview_only else [_signed_url_from_uri(uri) for uri in figure_uris]
            if markdown_text and not preview_only:
                markdown_text = sign_published_figure_references(markdown_text, dict(zip(figure_uris, figure_urls)))
            pages.append(
                {
                    "page_index": page.get("page_index"),
                    "markdown_uri": None if preview_only else markdown_uri,
                    "markdown_text": markdown_text,
                    "ocr_overlay_uri": None if preview_only else ocr_overlay_uri,
                    "ocr_overlay_url": signed_ocr_overlay_url,
                    "layout_overlay_uri": None if preview_only else layout_overlay_uri,
                    "layout_overlay_url": signed_layout_overlay_url,
                    "figure_uris": [] if preview_only else figure_uris,
                    "figure_urls": figure_urls,
                    "tables": compact_tables,
                    "synthetic": bool(page.get("synthetic")) if "synthetic" in page else None,
                    "synthetic_source": page.get("synthetic_source"),
                    "pdf_variant_used": page.get("pdf_variant_used"),
                }
            )
    has_hakodate_output = _payload_has_hakodate_output_content(parsed if isinstance(parsed, dict) else None, order_id=order_id)
    if has_hakodate_output and not pages:
        pages = [
            {
                "page_index": 1,
                "markdown_uri": None,
                "markdown_text": None,
                "ocr_overlay_uri": None,
                "ocr_overlay_url": None,
                "layout_overlay_uri": None,
                "layout_overlay_url": None,
                "figure_uris": [],
                "figure_urls": [],
                "tables": [],
                "synthetic": True,
                "synthetic_source": "hakodate_overlay_only",
                "pdf_variant_used": None,
            }
        ]
    evidence_missing = _ocr_evidence_missing_artifacts(parsed if isinstance(parsed, dict) else None)
    if (not has_hakodate_output and "overlay_pages" in evidence_missing) or not pages:
        return None, "ocr_evidence_recovery_required"
    combined_urls: dict[str, str | None] = {}
    if not preview_only:
        combined = parsed.get("combined") if isinstance(parsed.get("combined"), dict) else {}
        combined_urls = {
            key: _signed_url_from_uri(value) for key, value in combined.items() if isinstance(value, str)
            and key != "raw_pdf"
        }
        if raw_document_id:
            from urllib.parse import quote
            combined_urls["raw_pdf"] = f"/api/orders/{quote(order_id, safe='')}/document?document_id={quote(raw_document_id, safe='')}"
    table_box = None
    table_units = None
    grid_column_edges = None
    grid_row_edges = None
    grid_detection_status = "ready"
    grid_detection_deferred_reason = None
    grid_params = {
        "grid_dpi": 300,
        "grid_line_scale": 30,
        "grid_line_scale_horizontal": 30,
        "grid_line_scale_vertical": 30,
        "grid_line_min_ratio": 0.6,
        "grid_line_merge_gap": 2,
        "grid_line_merge_tolerance": 0.02,
        "grid_expected_columns": 0,
        "grid_qty_gap_tolerance": 0.02,
        "grid_left_date_ratio": 0.2,
    }
    template = facility_template
    if isinstance(template, dict):
        table_box, table_units, grid_column_edges, grid_row_edges = _resolve_ocr_pages_grid_metadata(
            template=template,
            pages=pages,
            existing_table_box=table_box,
            existing_table_units=table_units,
            existing_grid_column_edges=grid_column_edges,
            existing_grid_row_edges=grid_row_edges,
            allow_expensive_detection=False,
        )
        for key in grid_params.keys():
            if key in template:
                grid_params[key] = template.get(key)
    missing_grid_parts: list[str] = []
    if not table_box:
        missing_grid_parts.append("table_box")
    if not grid_column_edges:
        missing_grid_parts.append("grid_column_edges")
    if not grid_row_edges:
        missing_grid_parts.append("grid_row_edges")
    if missing_grid_parts:
        grid_detection_status = "deferred"
        grid_detection_deferred_reason = f"missing_template_grid_metadata:{','.join(missing_grid_parts)}"
    requested_strategy = hakodate_assignment_service.normalize_quantity_assignment_strategy(
        quantity_assignment_strategy or "hakodate"
    )
    hakodate_preview = None
    if requested_strategy == "hakodate":
        hakodate_preview = _build_hakodate_overlay_preview(
            order_id=order_id,
            document_uri=str(document_uri or "").strip() or None,
        )
        hakodate_overlay_url = hakodate_preview.get("overlay_url")
        for page_index, page in enumerate(pages):
            if not isinstance(page, dict):
                continue
            # In Hakodate mode the backend-generated Hakodate overlay is the
            # only preview image source. Do not expose legacy/yomitoku overlay
            # URLs on this endpoint, otherwise old clients can accidentally
            # render the wrong image under the Hakodate UI.
            page["ocr_overlay_uri"] = None
            page["ocr_overlay_url"] = None
            page["hakodate_overlay_url"] = hakodate_overlay_url
            page["hakodate_overlay_uri"] = hakodate_preview.get("overlay_uri")
            page["hakodate_overlay_status"] = hakodate_preview.get("status")
            page["hakodate_overlay_blockers"] = list(hakodate_preview.get("blockers") or [])
            page["hakodate_overlay_message"] = hakodate_preview.get("message")

    page_indexes = [
        int(page.get("page_index"))
        for page in pages
        if isinstance(page, dict) and page.get("page_index") is not None
    ]
    active_page_index = page_indexes[0] if page_indexes else None
    return (
        {
            "order_id": order_id,
            "engine": parsed.get("engine"),
            "ocr_job_binding_error": job_binding_error,
            "template_id": parsed.get("template_id"),
            "facility_id": parsed.get("facility_id"),
            "pages": pages,
            "page_count": len(pages),
            "active_page_index": active_page_index,
            "table_page_index": active_page_index,
            "combined": combined_urls,
            "table_box": table_box,
            "table_units": table_units,
            "grid_column_edges": grid_column_edges,
            "grid_row_edges": grid_row_edges,
            "grid_params": grid_params,
            "grid_detection_status": grid_detection_status,
            "grid_detection_deferred_reason": grid_detection_deferred_reason,
            "quantity_assignment_strategy": requested_strategy,
            "hakodate_overlay_status": hakodate_preview.get("status") if isinstance(hakodate_preview, dict) else None,
            "hakodate_overlay_blockers": (
                list(hakodate_preview.get("blockers") or [])
                if isinstance(hakodate_preview, dict)
                else []
            ),
            "hakodate_overlay_message": hakodate_preview.get("message") if isinstance(hakodate_preview, dict) else None,
            "hakodate_assignment": hakodate_preview.get("assignment") if isinstance(hakodate_preview, dict) else None,
        },
        None,
    )


def _parse_grid_table_box(template: dict[str, Any]) -> list[float] | None:
    raw_box = template.get("grid_table_box") or template.get("table_box")
    if not isinstance(raw_box, list) or len(raw_box) < 4:
        return None
    try:
        return [float(value) for value in raw_box[:4]]
    except (TypeError, ValueError):
        return None


def _parse_grid_edges(template: dict[str, Any], key: str) -> list[float] | None:
    raw_edges = template.get(key)
    if not isinstance(raw_edges, list) or len(raw_edges) < 2:
        return None
    try:
        return [float(value) for value in raw_edges]
    except (TypeError, ValueError):
        return None


def _expected_grid_columns(template: dict[str, Any]) -> int:
    try:
        expected = int(template.get("grid_expected_columns") or 0)
    except (TypeError, ValueError):
        expected = 0
    if expected >= 2:
        return expected
    grid_columns = template.get("grid_columns")
    if isinstance(grid_columns, list) and len(grid_columns) >= 2:
        return len(grid_columns)
    return 0


def _synthesize_grid_column_edges(table_box: list[float] | None, template: dict[str, Any]) -> list[float] | None:
    if not isinstance(table_box, list) or len(table_box) < 4:
        return None
    expected = _expected_grid_columns(template)
    if expected < 2:
        return None
    left = float(table_box[0])
    right = float(table_box[2])
    span = right - left
    if span <= 0:
        return None
    return [left + span * idx / expected for idx in range(expected + 1)]


def _detect_grid_from_page_overlay(
    pages: list[dict[str, object]],
    template: dict[str, Any],
) -> GridDetectionResult | None:
    overlay_candidates: list[str] = []
    for page in pages:
        for key in ("layout_overlay_uri", "ocr_overlay_uri"):
            uri = page.get(key)
            if isinstance(uri, str) and uri:
                overlay_candidates.append(uri)
    for uri in overlay_candidates:
        try:
            overlay_bytes = load_bytes_from_uri(uri)
            detected = detect_table_grid_image(overlay_bytes, template)
        except Exception:  # noqa: BLE001
            detected = None
        if detected:
            return detected
    return None


def _resolve_ocr_pages_grid_metadata(
    *,
    template: dict[str, Any],
    pages: list[dict[str, object]],
    existing_table_box: list[float] | None,
    existing_table_units: str | None,
    existing_grid_column_edges: list[float] | None,
    existing_grid_row_edges: list[float] | None,
    allow_expensive_detection: bool,
) -> tuple[list[float] | None, str | None, list[float] | None, list[float] | None]:
    table_box = existing_table_box or _parse_grid_table_box(template)
    units = existing_table_units
    if not units:
        raw_units = template.get("units")
        if isinstance(raw_units, str) and raw_units:
            units = raw_units
    column_edges = existing_grid_column_edges or _parse_grid_edges(template, "grid_column_edges")
    row_edges = existing_grid_row_edges or _parse_grid_edges(template, "grid_row_edges")

    if table_box and column_edges and row_edges:
        return table_box, units, column_edges, row_edges

    synthesized_edges = _synthesize_grid_column_edges(table_box, template)
    if table_box and synthesized_edges:
        return table_box, units, synthesized_edges, row_edges

    if allow_expensive_detection:
        detected_grid = _detect_grid_from_page_overlay(pages, template)
        if detected_grid:
            return (
                table_box or list(detected_grid.table_box),
                units,
                column_edges or list(detected_grid.column_edges),
                row_edges or list(detected_grid.row_edges),
            )

    return table_box, units, column_edges, row_edges


def detect_order_grid(
    order_id: str,
    table_box: Optional[list[float]] = None,
    grid_params: Optional[dict] = None,
):
    with session_scope() as session:
        order = session.get(Order, order_id)
        if not order:
            return None, "order_not_found", None
        document_uri = order.document_uri
        facility_id = order.facility_code
        if not document_uri:
            return None, "document_missing", None
        if not facility_id:
            return None, "facility_unresolved", None
        try:
            selected_pdf_receipt = capture_selected_pdf_receipt(session, order)
            configured_input = _capture_selected_order_config(session, order)
        except ValueError as exc:
            return None, str(exc), {"reason": str(exc)}
    if not document_uri:
        return None, "document_missing", None
    if not facility_id:
        return None, "facility_unresolved", None
    template = deepcopy(configured_input["facility"]["fax_template"])
    if not isinstance(template, dict) or not template:
        return None, "template_not_found", None
    override_box = None
    if isinstance(table_box, list) and len(table_box) >= 4:
        try:
            override_box = [float(value) for value in table_box[:4]]
        except (TypeError, ValueError):
            override_box = None
    template_to_use = dict(template)
    if override_box:
        template_to_use["grid_table_box"] = override_box
        template_to_use["table_box"] = override_box
    grid_source = None
    if isinstance(grid_params, dict) and grid_params:
        for key, value in grid_params.items():
            if not key.startswith("grid_"):
                continue
            if value is None:
                continue
            if key == "grid_auto_table_box":
                if isinstance(value, bool):
                    template_to_use[key] = value
                elif isinstance(value, str):
                    template_to_use[key] = value.strip().lower() in {"1", "true", "yes", "on"}
                continue
            if key == "grid_auto_use_raw_edges":
                if isinstance(value, bool):
                    template_to_use[key] = value
                elif isinstance(value, str):
                    template_to_use[key] = value.strip().lower() in {"1", "true", "yes", "on"}
                continue
            if key == "grid_source":
                if isinstance(value, str):
                    grid_source = value.strip().lower()
                continue
            if key in {
                "grid_dpi",
                "grid_line_scale",
                "grid_line_scale_horizontal",
                "grid_line_scale_vertical",
                "grid_line_merge_gap",
                "grid_expected_columns",
            }:
                try:
                    parsed = int(value)
                except (TypeError, ValueError):
                    continue
                if parsed < 0:
                    continue
                template_to_use[key] = parsed
                continue
            try:
                parsed = float(value)
            except (TypeError, ValueError):
                continue
            template_to_use[key] = parsed
    try:
        import cv2  # noqa: F401
    except Exception:  # noqa: BLE001
        return None, "grid_not_found", {"reason": "grid_detector_unavailable"}
    try:
        from src.services.storage_service import load_selected_pdf_bytes
        pdf_bytes = load_selected_pdf_bytes(document_uri, selected_pdf_receipt)
    except Exception:  # noqa: BLE001
        return None, "document_load_failed", None
    if grid_source not in {None, "pdf"}:
        return None, "grid_source_receipt_required", {"reason": "unverified_derived_grid_source"}
    try:
        selected_page = _authored_geometry_page({"facility": {"fax_template": template}})
    except ValueError as exc:
        return None, str(exc), {"reason": str(exc)}
    import fitz
    with fitz.open(stream=bytes(pdf_bytes), filetype="pdf") as selected_document:
        if selected_page > selected_document.page_count:
            return None, "selected_pdf_page_invalid", {"reason": "authored_page_absent"}
    template_to_use["page"] = selected_page
    grid = detect_table_grid(pdf_bytes, template_to_use)
    source = "pdf"
    if not grid:
        table_box = template_to_use.get("grid_table_box") or template_to_use.get("table_box") or [0, 0, 1, 1]
        try:
            table_box = [float(value) for value in table_box[:4]]
        except (TypeError, ValueError):
            table_box = [0, 0, 1, 1]
        expected = int(template_to_use.get("grid_expected_columns", 0) or 0)
        if expected <= 0:
            grid_columns = template_to_use.get("grid_columns") or []
            expected = len(grid_columns)
        reason = "grid_not_found"
        if isinstance(table_box, list) and any(value > 1.5 for value in table_box):
            reason = "table_box_units_mismatch"
        elif expected <= 1:
            reason = "expected_columns_missing"
        return None, "grid_not_found", {"reason": reason, "expected_columns": expected, "table_box": table_box}
    return (
        {
            "table_box": grid.table_box,
            "grid_column_edges": grid.column_edges,
            "grid_row_edges": grid.row_edges,
            "confidence": grid.confidence,
            "fallback": False,
            "source": source,
            "table_units": "normalized",
        },
        None,
        None,
    )
