"""Process state, execution context, and write ownership fences."""

from src.staging_data import order_runtime_setting as _runtime_setting
from typing import Any
from contextvars import ContextVar, copy_context
from contextlib import contextmanager, nullcontext
from copy import deepcopy
import re
import time
import threading
from concurrent.futures import TimeoutError
from loguru import logger
from datetime import datetime, timedelta
from src.db import session_scope
from src.models.order import Order
from src.models.order_ocr_cache import OrderOcrCache
from src.models.order_ocr_evidence_run import OrderOcrEvidenceRun  # noqa: F401
from src.models.order_sheet_draft import OrderSheetDraft  # noqa: F401
from src.models.order_workflow_state import OrderWorkflowState  # noqa: F401
from src.models.ocr_job import OcrJob
from src.services import config_service, menu_service
from src.services import ocr_evidence_service, draft_sheet_service
from src.services.ocr_job_service import (
    update_job,
    get_stale_minutes as get_ocr_job_stale_minutes,
    update_job_for_workflow_attempt,
    merge_own_job_metrics_patch,
    REPARSE_REQUEST_FIELDS,
    own_pipeline_delivery_matches,
)
from src.services.workflow_attempt_guard_service import (
    lock_actual_write_ownership,
    lock_current_synchronous_cache_write,
    synchronous_input_versions,
    current_nonworkflow_execution,
    workflow_execution_context,
    capture_selected_pdf_receipt,
    processing_start_read_input,
    _json_snapshot,
    snapshots_equal,
)
from .menu_position import _build_position_menu_entries_safe
from .primitives import _normalize_sheet_week_value, _read_reparse_float_env


_workflow_ocr_attempt_id: ContextVar[str | None] = ContextVar("workflow_ocr_attempt_id", default=None)


_workflow_ocr_revision: ContextVar[int | None] = ContextVar("workflow_ocr_revision", default=None)


_workflow_ocr_job_id: ContextVar[str | None] = ContextVar("workflow_ocr_job_id", default=None)


_workflow_ocr_order_id: ContextVar[str | None] = ContextVar("workflow_ocr_order_id", default=None)


WORKFLOW_V2_META_KEY = "workflow_v2"


def _workflow_attempt_write_fence(session: Any, job_id: str, order_id: str, *, source_failure: str | None = None) -> bool:
    """Fence workflow-owned writes with the queue-captured revision and attempt."""
    workflow_attempt_id = _workflow_ocr_attempt_id.get()
    expected_workflow_revision = _workflow_ocr_revision.get()
    return lock_actual_write_ownership(
        session,
        job_id=job_id,
        workflow_attempt_id=workflow_attempt_id,
        order_id=order_id,
        expected_workflow_revision=expected_workflow_revision,
        source_failure=source_failure,
    )


def _capture_selected_order_config(session: Any, order: Order, *, read_only: bool = False) -> dict[str, Any]:
    from src.services.workflow_attempt_guard_service import _order_execution_input, selected_order_template_input

    if read_only:
        _, receipt = selected_order_template_input(session, order)
        return config_service.capture_authored_processing_config(
            order.facility_code, selected_authored_version=receipt["authored_version"],
        )
    return _order_execution_input(session, order, lock=True)["configured_input"]


def _capture_synchronous_cache_write_input(order_id: str, *, write_session: Any = None, for_materialization: bool = False, _analysis=None, _for_read_projection: bool = False, _read_operation=None) -> dict[str, Any] | None:
    """Capture the exact operator-read inputs required for a later cache CAS."""
    if _read_operation is not None and (
            not _for_read_projection
            or not isinstance(_read_operation, ocr_evidence_service._EvidenceReadOperation)
            or not _read_operation.active or _read_operation.session is not write_session):
        raise ValueError("evidence_read_operation_not_command_proof")
    with (nullcontext(write_session) if write_session is not None else session_scope()) as session:
        from src.services.initial_saved_import_service import get_binding, execution_input, processing_input
        from src.services.initial_saved_source_service import source_receipt
        imported = get_binding(session, order_id)
        if imported is not None:
            captured = processing_input(session, imported) if for_materialization else execution_input(session, imported)
            snapshot = imported["snapshot"]
            result = {"order_id": order_id, "workflow_revision": snapshot["workflow"]["revision"],
                    "workflow_meta": deepcopy(snapshot["workflow"]["secondary_actions_json"]),
                    "draft_id": snapshot["draft"]["id"], "evidence_run_id": snapshot["workflow"]["evidence_run_id"],
                    "draft_base_evidence_run_id": snapshot["draft"]["base_evidence_run_id"],
                    "evidence": snapshot["evidence"], "draft": snapshot["draft"],
                    "configured_input": captured["configured_input"], "physical_menu_entries": captured["physical_menu_entries"],
                    "input_versions": {"order_lines": snapshot["lines"], "draft": snapshot["draft"], "evidence": snapshot["evidence"]},
                    "initial_saved_import": captured["initial_saved_import"],
                    "initial_saved_source_receipt": source_receipt(snapshot)}
            if _for_read_projection:
                result.update(read_projection_only=True, order_lines=snapshot["lines"], input_versions=None)
            return result
        order = session.get(Order, order_id)
        workflow = session.get(OrderWorkflowState, order_id)
        if order is None or workflow is None or not isinstance(workflow.revision, int):
            return None
        if not _normalize_sheet_week_value(order.week_code):
            return None
        evidence_run_id = str(workflow.evidence_run_id or "").strip()
        evidence = session.get(OrderOcrEvidenceRun, evidence_run_id) if evidence_run_id else None
        if evidence is None or evidence.order_id != order_id:
            return None
        rejection = ocr_evidence_service.evidence_run_selectability_error(
            evidence, _analysis=_analysis, _read_operation=_read_operation)
        if rejection == "evidence_unusable":
            return None
        if rejection is not None:
            raise ocr_evidence_service.SelectedEvidenceRejected(rejection)
        if evidence.template_version_id != workflow.template_version_id:
            return None
        draft_id = str(workflow.draft_id or "").strip() or None
        draft_base_evidence_run_id = None
        draft = None
        if draft_id:
            draft = session.get(OrderSheetDraft, draft_id)
            if draft is None or draft.order_id != order_id:
                return None
            draft_base_evidence_run_id = str(draft.base_evidence_run_id or "").strip() or None
            if draft_base_evidence_run_id != evidence_run_id:
                return None
            if draft.template_version_id != evidence.template_version_id:
                return None
            draft_payload = draft.draft_sheet_json
            if not isinstance(draft_payload, dict) or any(
                draft_payload.get(key) and draft_payload[key] != evidence_run_id
                for key in ("base_evidence_run_id", "evidence_run_id")
            ):
                return None
        cache = None if _for_read_projection else session.get(OrderOcrCache, order_id)
        pdf_receipt = capture_selected_pdf_receipt(session, order)
        if _for_read_projection:
            # A read needs the same lines, not a copy of every OCR/cache body
            # used exclusively by the later write CAS.
            projection_lines = [
                deepcopy({column.key: getattr(row, column.key) for column in row.__table__.columns})
                for row in sorted(order.lines, key=lambda row: row.id)
            ]
            input_versions = None
        else:
            input_versions = synchronous_input_versions(order, evidence, draft, cache, seal_ocr=for_materialization)
            input_versions["selected_pdf_receipt"] = pdf_receipt
        if _for_read_projection:
            # Only the canonical menu payload is consumed by the read candidate.
            # Keep the full acceptance payload: its digest covers every key.
            from src.services.recognition_acceptance_service import KEY as acceptance_key
            payload = evidence.payload_json if isinstance(evidence.payload_json, dict) else {}
            if (evidence.artifact_manifest_json or {}).get(acceptance_key) is not None:
                read_payload = deepcopy(payload)
            else:
                read_payload = ocr_evidence_service._extract_evidence_payload(
                    {key: value for key, value in payload.items()
                     if key not in {"diagnostic_pipeline_output", "_ocr_execution"}},
                    _analysis=_analysis,
                )
            captured_evidence = {"id": evidence.id, "payload_json": read_payload}
        else:
            captured_evidence = ocr_evidence_service._serialize_evidence_run(evidence, include_payload=True, _analysis=_analysis)
        return {
            **({"read_projection_only": True, "order_lines": projection_lines} if _for_read_projection else {}),
            "order_id": order_id,
            "order_lines_updated_at": order.lines_updated_at,
            "workflow_revision": workflow.revision,
            "workflow_meta": deepcopy(workflow.secondary_actions_json or {}),
            "evidence_run_id": evidence_run_id,
            "draft_id": draft_id,
            "draft_base_evidence_run_id": draft_base_evidence_run_id,
            "cache_exists": cache is not None,
            "cache_updated_at": cache.updated_at if cache is not None else None,
            "input_versions": input_versions,
            "evidence": captured_evidence,
            "draft": deepcopy(draft_sheet_service._serialize_draft(draft)) if draft is not None else None,
            "selected_pdf_receipt": pdf_receipt,
            "configured_input": _capture_selected_order_config(session, order, read_only=_for_read_projection),
            "physical_menu_entries": _json_snapshot(_build_position_menu_entries_safe(order.week_code, order.facility_code, session=session)),
        }


def _synchronous_cache_write_fence(
    session: Any,
    order_id: str,
    write_input: dict[str, Any] | None,
    *, source_failure: str | None = None,
) -> bool:
    if not isinstance(write_input, dict) or write_input.get("order_id") != order_id or write_input.get("read_projection_only"):
        return False
    if write_input.get("initial_saved_import") is not None:
        from src.services.workflow_attempt_guard_service import lock_order_execution_input, lock_current_execution_write
        from src.services.initial_saved_import_service import materialization_input_matches
        try:
            if not materialization_input_matches(session, order_id, write_input):
                return False
            if write_input.get("physical_menu_entries") and not snapshots_equal(
                    write_input["physical_menu_entries"], _json_snapshot(_build_position_menu_entries_safe(
                        session.get(Order, order_id).week_code, session.get(Order, order_id).facility_code, session=session))):
                return False
            if "output_ocr_menu_defaults" in write_input:
                names = list(dict.fromkeys(str(entry.get("menu_name") or "").strip() for entry in write_input["output_ocr_menu_entries"]))
                if not snapshots_equal(write_input["output_ocr_menu_defaults"], menu_service.resolve_menu_defaults_in_session(
                        session, names, session.get(Order, order_id).facility_code)[0] if names else {}):
                    return False
            return (lock_order_execution_input(session, order_id) is not None
                    and lock_current_execution_write(session, order_id))
        except (ValueError, KeyError):
            return False
    order = session.get(Order, order_id)
    if order is None or not config_service.captured_processing_config_matches(order.facility_code, write_input.get("configured_input")):
        return False
    if not snapshots_equal(write_input.get("physical_menu_entries"), _build_position_menu_entries_safe(order.week_code, order.facility_code, session=session)):
        return False
    if "output_ocr_menu_defaults" in write_input:
        entries = write_input.get("output_ocr_menu_entries")
        if not isinstance(entries, list):
            return False
        names = list(dict.fromkeys(str(entry.get("menu_name") or "").strip() for entry in entries))
        if not snapshots_equal(write_input["output_ocr_menu_defaults"], menu_service.resolve_menu_defaults_in_session(session, names, order.facility_code)[0] if names else {}):
            return False
    return lock_current_synchronous_cache_write(
        session,
        source_failure=source_failure,
        order_id=order_id,
        expected_order_lines_updated_at=write_input.get("order_lines_updated_at"),
        expected_workflow_revision=write_input.get("workflow_revision"),
        expected_evidence_run_id=write_input.get("evidence_run_id"),
        expected_draft_id=write_input.get("draft_id"),
        expected_draft_base_evidence_run_id=write_input.get("draft_base_evidence_run_id"),
        expected_cache_exists=write_input.get("cache_exists") is True,
        expected_cache_updated_at=write_input.get("cache_updated_at"),
        expected_input_versions=write_input.get("input_versions"),
    )


def _synchronous_draft_input_matches(write_input: dict[str, Any] | None, draft: Any) -> bool:
    if not isinstance(write_input, dict):
        return False
    captured_draft = write_input.get("draft")
    return isinstance(draft, dict) and isinstance(captured_draft, dict) and draft == captured_draft


@contextmanager
def workflow_ocr_write_context(workflow_attempt_id: str | None, expected_workflow_revision: int | None, job_id: str | None = None, order_id: str | None = None):
    attempt_token = _workflow_ocr_attempt_id.set(workflow_attempt_id)
    revision_token = _workflow_ocr_revision.set(expected_workflow_revision)
    job_token = _workflow_ocr_job_id.set(job_id)
    order_token = _workflow_ocr_order_id.set(order_id)
    try:
        with workflow_execution_context(job_id, order_id, workflow_attempt_id, expected_workflow_revision):
            yield
    finally:
        _workflow_ocr_order_id.reset(order_token)
        _workflow_ocr_job_id.reset(job_token)
        _workflow_ocr_revision.reset(revision_token)
        _workflow_ocr_attempt_id.reset(attempt_token)


def _update_ocr_execution_job(job_id: str, **updates: Any) -> dict[str, Any] | None:
    attempt = _workflow_ocr_attempt_id.get()
    if attempt is not None:
        if updates.get("status") in {"done", "failed", "error", "completed", "success"}:
            updates.pop("status", None)
            updates.pop("error_message", None)
        if updates.get("metrics") is None:
            updates.pop("metrics", None)
        updated, accepted = update_job_for_workflow_attempt(
            job_id, attempt, order_id=_workflow_ocr_order_id.get(),
            expected_workflow_revision=_workflow_ocr_revision.get(), **updates,
        )
        return updated if accepted else None
    return update_job(job_id, actual_order_id=(current_nonworkflow_execution() or {}).get("order_id"), **updates)


def _read_reparse_stage_timeout_seconds(processing_stage: str) -> float:
    normalized_stage = re.sub(r"[^a-z0-9]+", "_", str(processing_stage or "").strip().lower()).strip("_")
    stale_budget = max((get_ocr_job_stale_minutes() * 60) - 60, 60)
    default_timeout = float(min(max(stale_budget, 60), 600))
    if normalized_stage:
        specific_name = f"OCR_REPARSE_{normalized_stage.upper()}_TIMEOUT_SECONDS"
        specific_value = _runtime_setting(specific_name)
        if specific_value is not None:
            try:
                parsed = float(str(specific_value).strip())
                return max(parsed, 30.0)
            except Exception:
                pass
    return _read_reparse_float_env(
        "OCR_REPARSE_STAGE_TIMEOUT_SECONDS",
        default_timeout,
        min_value=30.0,
    )


def _run_reparse_with_heartbeat(
    job_id: str,
    *,
    processing_stage: str,
    func,
    result_state: str = "processing",
    metrics_patch: dict[str, Any] | None = None,
    timeout_marks_job_failed: bool = True,
    timeout_seconds_override: float | None = None,
):
    interval_seconds = _read_reparse_float_env(
        "OCR_REPARSE_HEARTBEAT_SECONDS",
        45.0,
        min_value=5.0,
    )
    if timeout_seconds_override is None:
        stage_timeout_seconds = _read_reparse_stage_timeout_seconds(processing_stage)
    else:
        stage_timeout_seconds = max(float(timeout_seconds_override), 0.01)
    done_event = threading.Event()
    result_holder: dict[str, Any] = {}
    error_holder: dict[str, BaseException] = {}

    def _run_func() -> None:
        try:
            result_holder["value"] = func()
        except BaseException as exc:  # noqa: BLE001
            error_holder["error"] = exc
        finally:
            done_event.set()

    captured_context = copy_context()
    worker = threading.Thread(
        target=lambda: captured_context.run(_run_func),
        name=f"reparse-stage-{job_id}-{processing_stage}",
        daemon=True,
    )
    worker.start()
    started_at = time.monotonic()
    while not done_event.wait(interval_seconds):
        elapsed = time.monotonic() - started_at
        if stage_timeout_seconds > 0 and elapsed >= stage_timeout_seconds:
            timeout_error = f"reparse_stage_timeout:{processing_stage}>{int(stage_timeout_seconds)}s"
            if timeout_marks_job_failed:
                try:
                    _update_reparse_job_progress(
                        job_id,
                        status="failed",
                        processing_stage=f"{processing_stage}_timeout",
                        result_state="hard_failed",
                        error_message=timeout_error,
                        metrics_patch={
                            **dict(metrics_patch or {}),
                            "error": timeout_error,
                            "stage_timeout_seconds": float(stage_timeout_seconds),
                        },
                    )
                except Exception as exc:  # noqa: BLE001
                    logger.debug(
                        "Reparse timeout update skipped job_id={} stage={} error={}",
                        job_id,
                        processing_stage,
                        str(exc),
                    )
            raise TimeoutError(timeout_error)
        try:
            _update_reparse_job_progress(
                job_id,
                status="running",
                processing_stage=processing_stage,
                result_state=result_state,
                metrics_patch=metrics_patch,
            )
        except Exception as exc:  # noqa: BLE001
            logger.debug(
                "Reparse heartbeat update skipped job_id={} stage={} error={}",
                job_id,
                processing_stage,
                str(exc),
            )
    if "error" in error_holder:
        raise error_holder["error"]
    return result_holder.get("value")


def _captured_reparse_read_input(order_id, *, write_session=None):
    job_id = _workflow_ocr_job_id.get() or (current_nonworkflow_execution() or {}).get("job_id")
    with (nullcontext(write_session) if write_session is not None else session_scope()) as session:
        if not job_id or not _workflow_attempt_write_fence(session, job_id, order_id):
            return None
        boundary = current_nonworkflow_execution()
        if boundary is not None:
            if boundary.get("order_id") != order_id:
                return None
            return processing_start_read_input()
        job = session.get(OcrJob, job_id)
        return deepcopy((job.metrics or {}).get("reparse_read_input")) if job is not None else None


_orders_cache_lock = threading.Lock()


_orders_cache: dict[tuple, tuple[float, list[dict]]] = {}


def _invalidate_orders_cache() -> None:
    with _orders_cache_lock:
        _orders_cache.clear()


def invalidate_orders_cache() -> None:
    _invalidate_orders_cache()


_daily_override_boundary = ContextVar("daily_override_boundary", default=None)


@contextmanager
def _ocr_result_transaction():
    boundary = current_nonworkflow_execution()
    before = deepcopy(boundary)
    try:
        with session_scope() as session:
            yield session
    except BaseException:
        if boundary is not None:
            boundary.clear()
            boundary.update(before)
        raise


def _extract_reparse_request_kwargs_from_job(job: dict[str, Any] | None) -> dict[str, Any]:
    metrics = job.get("metrics") if isinstance(job, dict) else None
    metrics = metrics if isinstance(metrics, dict) else {}
    if not all(key in metrics for key in REPARSE_REQUEST_FIELDS.values()):
        raise ValueError("reparse_original_request_missing")
    return {name: deepcopy(metrics[key]) for name, key in REPARSE_REQUEST_FIELDS.items()}


def _merge_ocr_job_metrics(job_id: str, patch: dict[str, Any] | None = None) -> dict[str, Any]:
    # The job service merges this explicit patch only after validating/locking.
    return dict(patch) if isinstance(patch, dict) else {}


def _update_reparse_job_progress(
    job_id: str,
    *,
    status: str | None = None,
    processing_stage: str | None = None,
    result_state: str | None = None,
    error_message: str | None = None,
    metrics_patch: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    metrics = _merge_ocr_job_metrics(job_id, metrics_patch)
    if processing_stage is not None:
        metrics["processing_stage"] = str(processing_stage or "").strip() or None
    if result_state is not None:
        metrics["result_state"] = str(result_state or "").strip() or None
    metrics["stage_updated_at"] = datetime.utcnow().isoformat()
    updates: dict[str, Any] = {
        "metrics": metrics,
    }
    if status is not None:
        updates["status"] = status
    if error_message is not None or (status in {"done", "success"} and result_state in {"applied", "draft_ready_blocked"}):
        updates["error_message"] = error_message
    workflow_attempt_id = _workflow_ocr_attempt_id.get()
    if workflow_attempt_id or current_nonworkflow_execution() is not None:
        # Actual-result transactions own terminal status, not progress.
        if status in {"done", "failed", "error", "completed", "success"}:
            status = None
            error_message = None
            updates.pop("status", None)
            updates.pop("error_message", None)
    if workflow_attempt_id:
        updated, accepted = update_job_for_workflow_attempt(
            job_id,
            workflow_attempt_id,
            order_id=_workflow_ocr_order_id.get(),
            expected_workflow_revision=_workflow_ocr_revision.get(),
            **updates,
        )
        return updated if accepted else None
    return update_job(
        job_id,
        actual_order_id=(current_nonworkflow_execution() or {}).get("order_id"),
        **updates,
    )


def _build_reparse_request_metadata(
    *,
    ocr_prompt: str | None,
    prompt_preset: str | None,
    requested_provider: str | None,
    ocr_model: str | None,
    llm_assist: bool,
) -> dict[str, Any]:
    return {
        "reparse_ocr_prompt": ocr_prompt,
        "reparse_prompt_preset": prompt_preset,
        "reparse_requested_provider": requested_provider,
        "reparse_ocr_model": ocr_model,
        "reparse_llm_assist": llm_assist,
    }


def _read_reparse_output_recovery_grace_seconds() -> float:
    raw = (
        _runtime_setting("OCR_REPARSE_OUTPUT_RECOVERY_GRACE_SECONDS")
        or _runtime_setting("OCR_PIPELINE_TIMEOUT_SECONDS")
        or "600"
    )
    try:
        parsed = float(str(raw).strip())
    except Exception:
        parsed = 600.0
    return max(parsed, 30.0)


def _mark_reparse_job_awaiting_output(
    job_id: str,
    *,
    input_reference: str | None,
    output_reference: str | None,
    metrics_patch: dict[str, Any] | None = None,
    error_message: str = "ocr_output_pending",
    recovery_delay_seconds: float | None = None,
) -> dict[str, Any] | None:
    if not output_reference:
        return None
    execution = current_nonworkflow_execution()
    order_id = _workflow_ocr_order_id.get() or (execution or {}).get("order_id")
    if not order_id:
        return None
    now = datetime.utcnow()
    delay_seconds = (
        max(float(recovery_delay_seconds), 30.0)
        if recovery_delay_seconds is not None
        else _read_reparse_output_recovery_grace_seconds()
    )
    with _ocr_result_transaction() as session:
        if not _workflow_attempt_write_fence(session, job_id, order_id):
            return None
        job = session.get(OcrJob, job_id)
        if (
            job is None or job.status not in {"running", "pending", "awaiting_output", "recovering"}
            or (job.metrics or {}).get("rerun_terminal_receipt") is not None
        ):
            return None
        metrics = dict(job.metrics or {})
        delivery = metrics.get("pipeline_delivery_receipt")
        if not own_pipeline_delivery_matches(job, input_reference, output_reference):
            return None
        receipt = {
            "job_id": job_id, "order_id": order_id,
            "workflow_attempt_id": _workflow_ocr_attempt_id.get(),
            "workflow_revision": _workflow_ocr_revision.get(),
            "execution_id": (execution or {}).get("execution_id"),
            "selected_document_id": metrics.get("selected_document_id"),
            "request_kwargs": _extract_reparse_request_kwargs_from_job({"metrics": metrics}),
            "input_reference": input_reference, "output_reference": output_reference,
            "selected_input_reference": job.input_reference,
            "pipeline_delivery_receipt": deepcopy(delivery),
        }
        metrics = merge_own_job_metrics_patch(metrics, metrics_patch)
        metrics.update({
            "processing_stage": "ocr_pipeline", "result_state": "awaiting_output",
            "error": "ocr_output_pending", "output_reference": output_reference,
            "input_reference": input_reference,
            "awaiting_output_since": str(metrics.get("awaiting_output_since") or now.isoformat()),
            "next_recovery_at": (now + timedelta(seconds=delay_seconds)).isoformat(),
            "stage_updated_at": now.isoformat(), "pending_receipt": receipt,
        })
        job.status = "awaiting_output"
        job.output_reference = output_reference
        job.error_message = error_message
        job.metrics = metrics
        job.updated_at = now
        session.flush()
        receipt = deepcopy(job.metrics["pending_receipt"])
    return {"outcome": "pending", "status": "awaiting_output",
            "output_reference": output_reference, "pending_receipt": receipt}


def is_own_pending_ocr_result(result, *, order_id, job_id, workflow_attempt_id=None,
                              workflow_revision=None, execution_id=None):
    if not isinstance(result, dict) or result.get("outcome") != "pending":
        return False
    if not (
        (isinstance(workflow_attempt_id, str) and bool(workflow_attempt_id)
         and type(workflow_revision) is int and workflow_revision >= 1 and execution_id is None)
        or (workflow_attempt_id is None and workflow_revision is None
            and isinstance(execution_id, str) and bool(execution_id))
    ):
        return False
    receipt = result.get("pending_receipt")
    return (
        isinstance(receipt, dict) and result.get("terminal_receipt") is None
        and result.get("status") == "awaiting_output"
        and bool(receipt.get("output_reference"))
        and result.get("output_reference") == receipt.get("output_reference")
        and receipt.get("job_id") == job_id and receipt.get("order_id") == order_id
        and receipt.get("workflow_attempt_id") == workflow_attempt_id
        and receipt.get("workflow_revision") == workflow_revision
        and receipt.get("execution_id") == execution_id
    )
