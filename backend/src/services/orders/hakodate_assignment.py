"""Order-scoped Hakodate assignment, projection, and comparison."""

from typing import Any, Optional
from copy import deepcopy
from src.db import session_scope
from src.models.order import Order
from src.models.order_workflow_state import OrderWorkflowState  # noqa: F401
from src.services import hakodate_assignment_service
from src.services import sheet_week_service
from src.services.workflow_attempt_guard_service import (
    current_nonworkflow_execution,
    processing_start_pdf_receipt,
    processing_start_read_input,
    snapshots_equal,
)
from .current_sheet import _resolve_llm_review_baseline, get_ocr_sheet
from .hakodate import (
    _apply_hakodate_sheet_output_to_sheet_payload,
    _augment_hakodate_ocr_payload_artifacts,
    _build_hakodate_evidence_assignment_from_payload,
    _build_hakodate_weekly_menu_base_sheet,
    _hakodate_owned_source,
    _hakodate_skeleton_rows_from_baseline,
    _payload_has_hakodate_evidence_records,
    _payload_has_hakodate_target_cells,
    _summarize_hakodate_assignment_payload,
    _summarize_sheet_quantity_payload,
    _validate_hakodate_owned_artifacts,
    _validate_selected_hakodate_artifacts,
)
from .order_config import _resolve_effective_sheet_template
from .repository import _load_order_ocr_cache, _save_order_ocr_cache
from .runtime import _capture_synchronous_cache_write_input, _workflow_ocr_job_id
from .sheet_cells import _CanonicalOcrProjectionError


def build_order_hakodate_assignment(
    order_id: str,
    *,
    strategy: str | None = None,
    grid_params: Optional[dict] = None,
    allow_artifact_repair: bool = True,
    evidence_run_override: dict[str, Any] | None = None,
    persist_artifact_repair: bool = True,
    synchronous_write_input: dict[str, Any] | None = None,
    expected_revision: int | None = None,
) -> tuple[dict[str, Any] | None, str | None]:
    job_owned = _workflow_ocr_job_id.get() is not None or current_nonworkflow_execution() is not None
    operator_write = allow_artifact_repair and persist_artifact_repair and not job_owned
    if operator_write:
        if expected_revision is None:
            return None, "workflow_revision_required"
        if type(expected_revision) is not int or expected_revision < 1:
            return None, "workflow_revision_invalid"
        with session_scope() as session:
            state = session.get(OrderWorkflowState, order_id)
            if state is None or state.revision != expected_revision:
                return None, "workflow_revision_conflict"
            if synchronous_write_input is None:
                synchronous_write_input = _capture_synchronous_cache_write_input(order_id, write_session=session)
        if synchronous_write_input is not None and synchronous_write_input.get("workflow_revision") != expected_revision:
            return None, "workflow_revision_conflict"
    if (
        synchronous_write_input is None and allow_artifact_repair
        and persist_artifact_repair and not job_owned
    ):
        return None, "synchronous_input_missing"
    _ = strategy
    _ = grid_params
    if not allow_artifact_repair and synchronous_write_input is None and not job_owned:
        try:
            synchronous_write_input = _capture_synchronous_cache_write_input(order_id)
        except ValueError as exc:
            return None, str(exc)
        if synchronous_write_input is None:
            return None, "synchronous_input_missing"
    captured_config = (synchronous_write_input or {}).get("configured_input")
    processing_input = processing_start_read_input() if job_owned else None
    if captured_config is None and job_owned:
        from src.services.workflow_attempt_guard_service import processing_start_configured_input
        captured_config = processing_start_configured_input()
    if not allow_artifact_repair and synchronous_write_input is not None:
        try:
            _validate_selected_hakodate_artifacts(synchronous_write_input["evidence"], synchronous_write_input)
        except ValueError as exc:
            return None, str(exc)
    if synchronous_write_input is not None and "hakodate_base_sheet" not in synchronous_write_input:
        base_sheet, base_error = _build_hakodate_weekly_menu_base_sheet(order_id, synchronous_write_input=synchronous_write_input)
        if base_error:
            return None, base_error
        synchronous_write_input["hakodate_base_sheet"] = deepcopy(base_sheet)
    with session_scope() as session:
        order = session.get(Order, order_id)
        if not order:
            return None, "order_not_found"
        facility_id = str(order.facility_code or "").strip() or None
        week_code = str(order.week_code or "").strip() or None
    if synchronous_write_input is not None:
        original_order = synchronous_write_input["input_versions"]["order"]
        facility_id, week_code = original_order["facility_code"], original_order["week_code"]
    elif processing_input is not None:
        facility_id, week_code = processing_input["order"]["facility_code"], processing_input["order"]["week_code"]
    if not facility_id:
        return None, "facility_missing"

    selected_evidence = evidence_run_override
    if selected_evidence is None and processing_input is not None:
        selected_evidence = processing_input.get("evidence")
    if isinstance(synchronous_write_input, dict):
        if selected_evidence is not None and selected_evidence != synchronous_write_input["evidence"]:
            return None, "synchronous_evidence_conflict"
        selected_evidence = synchronous_write_input["evidence"]
    if selected_evidence is not None:
        if selected_evidence.get("order_id") != order_id or not isinstance(selected_evidence.get("payload_json"), dict):
            return None, "evidence_lineage_missing"
        from src.services.recognition_acceptance_service import payload_for_evidence
        payload = payload_for_evidence(selected_evidence)
    else:
        return None, "evidence_lineage_missing"
    facility_config, template, effective_template_id, template_error = _resolve_effective_sheet_template(
        order_id=order_id,
        facility_id=facility_id,
        ocr_payload=payload,
        log_context="Hakodate assignment template lookup failed",
        facility_config=(captured_config or {}).get("facility"),
    )
    if not facility_config:
        return None, template_error or "facility_not_found"
    if not isinstance(template, dict):
        return None, template_error or "template_unresolved"

    template_to_use = dict(template)
    template_to_use["facility_id"] = facility_id
    month_id, week_start, week_end = sheet_week_service.parse_sheet_week_value(week_code)
    if week_start and week_end:
        from src.services import order_form_service

        template_to_use["hakodate_week_sheet_name"] = order_form_service._format_week_sheet_name(week_start, week_end)  # noqa: SLF001
    elif month_id:
        template_to_use["hakodate_week_sheet_name"] = str(week_code or "").strip()

    requested_strategy = hakodate_assignment_service.normalize_quantity_assignment_strategy(strategy)
    repaired_own_result = False
    try:
        needs_artifact_repair = allow_artifact_repair and (
            requested_strategy == "hakodate"
            or not _payload_has_hakodate_target_cells(payload)
            or not _payload_has_hakodate_evidence_records(payload, order_id=order_id)
        )
    except ValueError as exc:
        return None, str(exc)
    if needs_artifact_repair:
        repaired_payload = _augment_hakodate_ocr_payload_artifacts(
            order_id=order_id,
            payload=payload,
            template=template_to_use,
            force_hakodate=requested_strategy == "hakodate",
            selected_pdf_receipt=(synchronous_write_input or {}).get("selected_pdf_receipt"),
            configured_input=captured_config,
            synchronous_write_input=synchronous_write_input,
        )
        if (repaired_payload.get("hakodate_canonical_pipeline") or {}).get("status") == "blocked":
            return None, "hakodate_artifact_repair_failed"
        try:
            artifacts_complete = (
                _payload_has_hakodate_target_cells(repaired_payload)
                and _payload_has_hakodate_evidence_records(repaired_payload, order_id=order_id)
            )
        except ValueError as exc:
            return None, str(exc)
        if artifacts_complete:
            try:
                receipt = (synchronous_write_input or {}).get("selected_pdf_receipt") or processing_start_pdf_receipt()
                _validate_hakodate_owned_artifacts(repaired_payload,
                    _hakodate_owned_source(captured_config, receipt, synchronous_write_input))
            except ValueError as exc:
                return None, str(exc)
            payload = repaired_payload
            repaired_own_result = True
        else:
            return None, "hakodate_artifact_repair_failed"

    if (synchronous_write_input is not None or job_owned) and not repaired_own_result:
        try:
            if synchronous_write_input is not None:
                _validate_selected_hakodate_artifacts(selected_evidence, synchronous_write_input)
            else:
                receipt = (synchronous_write_input or {}).get("selected_pdf_receipt") or processing_start_pdf_receipt()
                _validate_hakodate_owned_artifacts(payload, _hakodate_owned_source(captured_config, receipt, synchronous_write_input))
        except ValueError as exc:
            return None, str(exc)
    try:
        baseline = _resolve_llm_review_baseline(
            order_id=order_id,
            payload=payload,
            template=template_to_use,
            **({"synchronous_write_input": processing_input} if current_nonworkflow_execution() is not None else {}),
        )
    except _CanonicalOcrProjectionError as exc:
        return None, str(exc)
    skeleton_rows = _hakodate_skeleton_rows_from_baseline(baseline)
    try:
        assignment = _build_hakodate_evidence_assignment_from_payload(
            order_id=order_id,
            facility_id=facility_id,
            template_id=effective_template_id or str(template_to_use.get("template_id") or "").strip() or None,
            payload=payload,
            facility_config=facility_config,
        )
    except ValueError as exc:
        return None, str(exc)
    assignment["baseline_source"] = baseline.get("baseline_source") if isinstance(baseline, dict) else None
    assignment["baseline_row_count"] = len(skeleton_rows)
    assignment["quantity_assignment_strategy"] = assignment.get("strategy")
    if not allow_artifact_repair and synchronous_write_input is not None:
        try:
            current_authority = _capture_synchronous_cache_write_input(order_id)
        except ValueError as exc:
            return None, str(exc)
        if current_authority is None or any(not snapshots_equal(synchronous_write_input.get(key), value) for key, value in current_authority.items()):
            return None, "synchronous_input_conflict"
    if repaired_own_result and persist_artifact_repair:
        saved = _save_order_ocr_cache(
            order_id,
            payload,
            job_id=_workflow_ocr_job_id.get(),
            synchronous_write_input=synchronous_write_input,
            augment_hakodate_artifacts=False,
            persist_evidence=False,
            refresh_workflow=False,
        )
        if saved is None:
            return None, "workflow_revision_conflict" if operator_write else "synchronous_input_conflict"
    return assignment, None


def build_order_hakodate_template_candidate(
    order_id: str,
) -> tuple[dict[str, Any] | None, str | None]:
    with session_scope() as session:
        order = session.get(Order, order_id)
        if not order:
            return None, "order_not_found"
        facility_id = str(order.facility_code or "").strip() or None
    if not facility_id:
        return None, "facility_missing"

    payload = _load_order_ocr_cache(order_id)
    payload = payload if isinstance(payload, dict) else {}
    facility_config, template, effective_template_id, template_error = _resolve_effective_sheet_template(
        order_id=order_id,
        facility_id=facility_id,
        ocr_payload=payload,
        log_context="Hakodate template candidate lookup failed",
    )
    if not facility_config:
        return None, template_error or "facility_not_found"
    if not isinstance(template, dict):
        return None, template_error or "template_unresolved"

    template_to_use = dict(template)
    template_to_use["facility_id"] = facility_id
    try:
        baseline = _resolve_llm_review_baseline(
            order_id=order_id,
            payload=payload,
            template=template_to_use,
        )
    except _CanonicalOcrProjectionError as exc:
        return None, str(exc)
    skeleton_rows = _hakodate_skeleton_rows_from_baseline(baseline)
    candidate = hakodate_assignment_service.build_facility_template_regeneration_candidate(
        template_to_use,
        facility_id=facility_id,
        skeleton_rows=skeleton_rows,
    )
    candidate["order_id"] = order_id
    candidate["facility_id"] = facility_id
    candidate["template_id"] = effective_template_id or template_to_use.get("template_id")
    candidate["baseline_source"] = baseline.get("baseline_source") if isinstance(baseline, dict) else None
    candidate["baseline_row_count"] = len(skeleton_rows)
    return candidate, None


def build_order_hakodate_projected_sheet(
    order_id: str,
    *,
    strategy: str | None = None,
    grid_params: Optional[dict] = None,
    evidence_run_override: dict[str, Any] | None = None,
    expected_revision: int | None = None,
    synchronous_write_input: dict[str, Any] | None = None,
    allow_artifact_repair: bool = True,
) -> tuple[dict[str, Any] | None, str | None]:
    job_owned = _workflow_ocr_job_id.get() is not None or current_nonworkflow_execution() is not None
    if evidence_run_override is None and not job_owned and synchronous_write_input is None:
        if expected_revision is None:
            return None, "workflow_revision_required"
        if type(expected_revision) is not int or expected_revision < 1:
            return None, "workflow_revision_invalid"
        with session_scope() as session:
            workflow = session.get(OrderWorkflowState, order_id)
            if workflow is None or workflow.revision != expected_revision:
                return None, "workflow_revision_conflict"
            synchronous_write_input = _capture_synchronous_cache_write_input(order_id, write_session=session)
        if synchronous_write_input is None:
            return None, "synchronous_input_missing"
    processing_input = processing_start_read_input() if synchronous_write_input is None and job_owned else None
    if synchronous_write_input is None and processing_input is None:
        return None, "synchronous_input_missing"
    if synchronous_write_input is not None and "hakodate_base_sheet" in synchronous_write_input:
        sheet, sheet_error = deepcopy(synchronous_write_input["hakodate_base_sheet"]), None
    else:
        sheet, sheet_error = _build_hakodate_weekly_menu_base_sheet(order_id, synchronous_write_input=synchronous_write_input, processing_read_input=processing_input)
    if sheet_error or not isinstance(sheet, dict):
        return None, sheet_error or "sheet_unavailable"
    if synchronous_write_input is not None:
        synchronous_write_input["hakodate_base_sheet"] = deepcopy(sheet)
    assignment, assignment_error = build_order_hakodate_assignment(
        order_id,
        strategy=strategy,
        grid_params=grid_params,
        evidence_run_override=evidence_run_override,
        allow_artifact_repair=allow_artifact_repair,
        persist_artifact_repair=evidence_run_override is None,
        expected_revision=expected_revision,
        synchronous_write_input=synchronous_write_input,
    )
    if assignment_error:
        return None, assignment_error
    if not isinstance(assignment, dict):
        return None, "assignment_unavailable"
    projected = _apply_hakodate_sheet_output_to_sheet_payload(
        base_sheet=sheet,
        assignment=assignment,
        facility_config=(synchronous_write_input or processing_input)["configured_input"]["facility"],
    )
    if isinstance(evidence_run_override, dict):
        projected["base_evidence_run_id"] = evidence_run_override.get("id")
    projection = projected.get("hakodate_evidence_projection")
    metrics = projection.get("metrics") if isinstance(projection, dict) else {}
    return {
        "order_id": order_id,
        "assignment": assignment,
        "projected_sheet": projected,
        "applied": list((projection or {}).get("applied") or []) if isinstance(projection, dict) else [],
        "skipped": list((projection or {}).get("skipped") or []) if isinstance(projection, dict) else [],
        "metrics": {
            "assignment_count": int((metrics or {}).get("assignment_count") or 0),
            "applied_count": int((metrics or {}).get("applied_count") or 0),
            "skipped_count": int((metrics or {}).get("skipped_count") or 0),
        },
    }, None


def build_order_quantity_assignment_comparison(
    order_id: str,
    *,
    strategy: str | None = None,
    grid_params: Optional[dict] = None,
    expected_revision: int | None = None,
) -> tuple[dict[str, Any] | None, str | None]:
    if expected_revision is None:
        return None, "workflow_revision_required"
    if type(expected_revision) is not int or expected_revision < 1:
        return None, "workflow_revision_invalid"
    with session_scope() as session:
        state = session.get(OrderWorkflowState, order_id)
        if state is None or state.revision != expected_revision:
            return None, "workflow_revision_conflict"
        synchronous_write_input = _capture_synchronous_cache_write_input(order_id, write_session=session)
    if synchronous_write_input is None:
        return None, "synchronous_input_missing"
    with session_scope() as session:
        if not session.get(Order, order_id):
            return None, "order_not_found"

    legacy_payload, legacy_error = get_ocr_sheet(order_id, synchronous_write_input=synchronous_write_input)
    hakodate_payload, hakodate_error = build_order_hakodate_assignment(
        order_id,
        strategy=strategy,
        grid_params=grid_params,
        synchronous_write_input=synchronous_write_input,
        expected_revision=expected_revision,
    )
    if hakodate_error:
        return None, hakodate_error
    return (
        {
            "order_id": order_id,
            "legacy": {
                "error": legacy_error,
                "summary": _summarize_sheet_quantity_payload(
                    legacy_payload if isinstance(legacy_payload, dict) else None
                ),
            },
            "hakodate": {
                "error": hakodate_error,
                "summary": _summarize_hakodate_assignment_payload(
                    hakodate_payload if isinstance(hakodate_payload, dict) else None
                ),
            },
        },
        None,
    )
