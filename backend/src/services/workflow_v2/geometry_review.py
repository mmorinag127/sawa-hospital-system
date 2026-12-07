"""Geometry review implementation for order_workflow_v2_service."""
from __future__ import annotations
from .commands import Any

from . import commands as state
from .commands import (
    HAKODATE_LIVE_RENDER_WIDTH,
    OcrJob,
    Path,
    WORKFLOW_REVISION_CONFLICT,
    base64,
    capture_reparse_read_input,
    capture_selected_pdf_receipt,
    copy,
    json,
    lock_selected_version_input,
    math,
    session_scope,
    tempfile,
    verify_selected_pdf_receipt,
)
from .commands import (
    _finalize_workflow_mutation,
    _get_or_create_workflow,
    _get_order_or_error,
    _get_order_service_module,
    _get_workflow,
    _get_workflow_readonly,
    _normalize_id,
    _now,
    _serialize_ocr_job,
    _serialize_workflow,
    _stable_json_hash,
    _workflow_meta,
    _workflow_revision,
    _write_workflow_meta,
    workflow_command,
)


def _normalize_quad_px(value: object) -> list[list[float]] | None:
    if not isinstance(value, list) or len(value) != 4:
        return None
    normalized: list[list[float]] = []
    for point in value:
        if not isinstance(point, list | tuple) or len(point) != 2:
            return None
        try:
            x = float(point[0])
            y = float(point[1])
        except (TypeError, ValueError):
            return None
        if x < 0 or y < 0:
            return None
        normalized.append([round(x, 2), round(y, 2)])
    return normalized



def get_quad_review(order_id: str, *, document_id: str | None = None) -> tuple[dict[str, Any] | None, str | None]:
    with session_scope() as session:
        order, error = _get_order_or_error(session, order_id)
        if error:
            return None, error
        workflow = _get_workflow_readonly(session, order.id)
        if workflow is None:
            return None, "workflow_not_initialized"
        meta = _workflow_meta(workflow)
        document_uri = _normalize_id(order.document_uri)
        ocr_job_id = _normalize_id(meta.get("ocr_job_id"))
        ocr_job = session.get(OcrJob, ocr_job_id) if ocr_job_id else None
        serialized_ocr_job = _serialize_ocr_job(ocr_job)
        saved_override = meta.get("quad_override") if isinstance(meta.get("quad_override"), dict) else None
        saved_override_error = None
        try:
            document_uri, selection = _get_order_service_module()._resolve_order_document_selection(session, order, document_id)
            if selection.get("error"):
                return None, selection["error"]
            selected_version = selection.get("selected_version_input")
            pdf_receipt = capture_selected_pdf_receipt(session, order, selected_version)
            start_input = capture_reparse_read_input(session, order)
            geometry_digest = _get_order_service_module().geometry_source_digest(pdf_receipt, start_input["configured_input"], {key: start_input["order"].get(key) for key in ("facility_code", "week_code")}, physical_entries=start_input["physical_menu_entries"])
            if saved_override is not None:
                try:
                    _get_order_service_module()._normalize_operator_quad_override(saved_override, selected_pdf_receipt=pdf_receipt, configured_input=start_input["configured_input"], order_input_identity={key: start_input["order"].get(key) for key in ("facility_code", "week_code")}, session=session)
                except ValueError:
                    saved_override = None
                    saved_override_error = "quad_source_input_changed"
        except ValueError as exc:
            return None, str(exc)
    if not document_uri:
        return None, "document_missing"

    try:
        from src.services.storage_service import load_selected_pdf_bytes
        pdf_bytes = load_selected_pdf_bytes(document_uri, pdf_receipt)
    except Exception as exc:  # noqa: BLE001
        return {
            "order_id": order_id,
            "error": "document_load_failed",
            "error_detail": str(exc),
        }, None

    from src.services.hakodate_fixed_quad_registration_service import (
        estimate_edge_locked_quad_from_pdf,
        render_pdf_page_to_bgr,
    )

    render_width = HAKODATE_LIVE_RENDER_WIDTH
    with tempfile.TemporaryDirectory(prefix="sawa_quad_review_") as tmp_dir:
        pdf_path = Path(tmp_dir) / f"{order_id}.pdf"
        pdf_path.write_bytes(pdf_bytes)
        selected_page = _get_order_service_module()._authored_geometry_page(start_input["configured_input"])
        estimate = estimate_edge_locked_quad_from_pdf(pdf_path, render_width=render_width, page=selected_page)
        image_bgr = render_pdf_page_to_bgr(str(pdf_path), width=render_width, page=selected_page)
    try:
        import cv2  # type: ignore

        ok, encoded = cv2.imencode(".png", image_bgr)
        image_png_base64 = base64.b64encode(encoded.tobytes()).decode("ascii") if ok else None
    except Exception as exc:  # noqa: BLE001
        image_png_base64 = None
        estimate = {
            **estimate,
            "render_warning": f"preview_encode_failed:{exc}",
        }

    return {
        "order_id": order_id,
        "status": "ready",
        "source_receipt": {
            "geometry_source_digest": geometry_digest,
            "physical_menu_entries": copy.deepcopy(start_input["physical_menu_entries"]),
            "selected_pdf_receipt": pdf_receipt,
            "selected_version_input": json.loads(json.dumps(selected_version, default=lambda value: value.isoformat())),
            "input_digest": _stable_json_hash(start_input),
            "configured_input_digest": _stable_json_hash(start_input["configured_input"]),
            "order_input_identity": {key: start_input["order"].get(key) for key in ("facility_code", "week_code")},
            "workflow_revision": start_input["workflow_revision"],
            "suggested_quad_px": _normalize_quad_px(estimate.get("refined_quad_px")),
        },
        "image_png_base64": image_png_base64,
        "image_size": estimate.get("image_size"),
        "estimate": estimate,
        "suggested_quad_px": _normalize_quad_px(estimate.get("refined_quad_px")),
        "saved_override": saved_override,
        "saved_override_error": saved_override_error,
        "ocr_job": serialized_ocr_job,
        "tolerance_policy": {
            "hit_rate_min": 0.78,
            "mean_abs_offset_px_ok_max": 4.5,
            "mean_abs_offset_px_hard_ng": 8.0,
            "gap_max_px_est_max": 140,
            "max_abs_offset_px_borderline_max": 24,
        },
        "coordinate_space": {"mode": "render_width", "width": render_width},
        "source": "workflow_v2_quad_review",
    }, None



@workflow_command
def save_quad_review_decision(
    order_id: str,
    *,
    decision: str,
    quad_px: object,
    source_receipt: dict[str, Any] | None = None,
    rotation_degrees: int = 0,
) -> tuple[dict[str, Any] | None, str | None]:
    if type(rotation_degrees) is not int or rotation_degrees not in (0, 180):
        return None, "quad_rotation_invalid"
    normalized_decision = _normalize_id(decision).lower()
    if normalized_decision not in {"approved_estimate", "manual_override"}:
        return None, "quad_decision_invalid"
    normalized_quad = _normalize_quad_px(quad_px)
    if normalized_quad is None:
        return None, "quad_px_invalid"
    if not isinstance(source_receipt, dict):
        return None, "quad_source_receipt_required"
    with session_scope() as session:
        order, error = _get_order_or_error(session, order_id)
        if error:
            return None, error
        workflow = _get_workflow(session, order.id)
        if workflow is None:
            return None, "workflow_not_initialized"
        if source_receipt.get("workflow_revision") != _workflow_revision(workflow):
            return None, WORKFLOW_REVISION_CONFLICT
        try:
            current_input = capture_reparse_read_input(session, order)
            if source_receipt.get("input_digest") != _stable_json_hash(current_input):
                return None, "quad_source_input_changed"
            if source_receipt.get("configured_input_digest") != _stable_json_hash(current_input["configured_input"]):
                return None, "quad_source_input_changed"
            if source_receipt.get("order_input_identity") != {key: current_input["order"].get(key) for key in ("facility_code", "week_code")}:
                return None, "quad_source_input_changed"
            selected = source_receipt.get("selected_version_input")
            if selected is not None and not lock_selected_version_input(session, order.id, selected):
                return None, "quad_source_input_changed"
            if source_receipt.get("selected_pdf_receipt") != capture_selected_pdf_receipt(session, order, selected):
                return None, "quad_source_input_changed"
            if not verify_selected_pdf_receipt(session, source_receipt.get("selected_pdf_receipt")):
                return None, "quad_source_input_changed"
            _get_order_service_module()._validate_geometry_source(source_receipt, source_receipt["selected_pdf_receipt"], current_input["configured_input"], source_receipt["order_input_identity"], session=session)
        except ValueError as exc:
            return None, str(exc)
        if normalized_decision == "approved_estimate" and normalized_quad != source_receipt.get("suggested_quad_px"):
            return None, "quad_estimate_mismatch"
        meta = _workflow_meta(workflow)
        source = "operator_approved_estimate" if normalized_decision == "approved_estimate" else "operator_manual"
        replacement = {
            # Map raw bottom corners to template top corners; the PDF stays intact.
            "quad_px": normalized_quad[2:] + normalized_quad[:2] if rotation_degrees == 180 else normalized_quad,
            "rotation_degrees": rotation_degrees,
            "quad_source": source,
            "decision": normalized_decision,
            "coordinate_space": {"mode": "render_width", "width": HAKODATE_LIVE_RENDER_WIDTH},
            "created_at": _now().isoformat(),
            "source_receipt": copy.deepcopy(source_receipt),
        }
        had_recognition_override = isinstance(meta.get("recognition_override"), dict)
        try:
            _save_geometry_override(meta, kind="quad", replacement=replacement)
        except ValueError as exc:
            return None, str(exc)
        meta["latest_ocr_error"] = None
        _write_workflow_meta(workflow, meta)
        if had_recognition_override or (workflow.state == "ocr_failed" and "quad_estimation_failed" in (workflow.blockers_json or [])):
            workflow.state = "context_confirmed"
            workflow.headline = "4点補正を保存しました。OCRを再実行できます"
            workflow.primary_action = "run_ocr"
            workflow.blockers_json = []
            workflow.warnings_json = []
            workflow.last_transition_at = _now()
        ocr_job_id = _normalize_id(meta.get("ocr_job_id"))
        ocr_job = session.get(OcrJob, ocr_job_id) if ocr_job_id else None
        revision_error = _finalize_workflow_mutation(session, workflow)
        if revision_error:
            return _serialize_workflow(workflow, ocr_job=ocr_job), revision_error
        return _serialize_workflow(workflow, ocr_job=ocr_job), None



def _axis_source_receipt(session, order, workflow, document_id=None):
    service = _get_order_service_module()
    uri, selection = service._resolve_order_document_selection(session, order, document_id)
    if selection.get("error"):
        raise ValueError(selection["error"])
    selected = selection.get("selected_version_input")
    captured = capture_reparse_read_input(session, order)
    receipt = {"selected_pdf_receipt": capture_selected_pdf_receipt(session, order, selected), "selected_version_input": json.loads(json.dumps(selected, default=lambda value: value.isoformat())), "input_digest": _stable_json_hash(captured), "configured_input_digest": _stable_json_hash(captured["configured_input"]), "order_input_identity": {key: captured["order"].get(key) for key in ("facility_code", "week_code")}, "workflow_revision": _workflow_revision(workflow)}
    receipt["physical_menu_entries"] = copy.deepcopy(captured["physical_menu_entries"])
    receipt["geometry_source_digest"] = service.geometry_source_digest(receipt["selected_pdf_receipt"], captured["configured_input"], receipt["order_input_identity"], physical_entries=captured["physical_menu_entries"])
    return receipt, captured



def _geometry_override_signature(kind: str, override: dict[str, Any] | None) -> dict[str, Any] | None:
    """Compare authored geometry and its canonical inputs, excluding save versions."""
    if not isinstance(override, dict):
        return None
    fields_by_kind = {
        "quad": ("quad_px", "coordinate_space"),
        "header_axis": ("corrected_xs", "coordinate_space"),
        "row_axis": ("corrected_ys", "body_day_boundary_indexes", "day_labels", "coordinate_space"),
    }
    fields = fields_by_kind.get(kind)
    if fields is None:
        raise ValueError("geometry_override_kind_invalid")
    receipt = override.get("source_receipt")
    source_fields = (
        "geometry_source_digest", "selected_pdf_receipt", "order_input_identity",
        "configured_input_digest", "physical_menu_entries",
    )
    source_identity = (
        {field: copy.deepcopy(receipt.get(field)) for field in source_fields}
        if isinstance(receipt, dict) else None
    )
    return {
        "kind": kind,
        **{field: copy.deepcopy(override.get(field)) for field in fields},
        "source_identity": source_identity,
    }



def _validate_recognition_override_archive(meta: dict[str, Any]) -> list:
    archive = meta.get("invalidated_recognition_overrides", [])
    if not isinstance(archive, list) or any(
        not isinstance(entry, dict)
        or not isinstance(entry.get("recognition_override"), dict)
        or entry.get("reason") != "recognition_checkpoint_geometry_changed"
        or entry.get("geometry_kind") not in {"quad", "header_axis", "row_axis"}
        or not isinstance(entry.get("invalidated_at"), str)
        or not entry["invalidated_at"].strip()
        for entry in archive
    ):
        raise ValueError("recognition_override_archive_invalid")
    return archive



def _invalidate_recognition_checkpoint_for_geometry_change(
    meta: dict[str, Any], *, kind: str, replacement: dict[str, Any],
) -> bool:
    """Expire a checkpoint only when its authored geometry actually changes."""
    archive = _validate_recognition_override_archive(meta)
    meta_key = {"quad": "quad_override", "header_axis": "header_axis_override", "row_axis": "row_axis_override"}[kind]
    if _geometry_override_signature(kind, meta.get(meta_key)) == _geometry_override_signature(kind, replacement):
        return False
    recognition_override = meta.get("recognition_override")
    if not isinstance(recognition_override, dict):
        return False
    meta["invalidated_recognition_overrides"] = archive
    archive.append({
        "recognition_override": copy.deepcopy(recognition_override),
        "reason": "recognition_checkpoint_geometry_changed",
        "geometry_kind": kind,
        "invalidated_at": _now().isoformat(),
    })
    meta.pop("recognition_override", None)
    meta["recognition_override_invalidation"] = {
        "reason": "recognition_checkpoint_geometry_changed",
        "geometry_kind": kind,
        "invalidated_at": _now().isoformat(),
    }
    return True



def _save_geometry_override(meta: dict[str, Any], *, kind: str, replacement: dict[str, Any]) -> None:
    _invalidate_recognition_checkpoint_for_geometry_change(meta, kind=kind, replacement=replacement)
    key = f"{kind}_override"
    # Checkpoints hash the whole dictionary, including receipt and creation time.
    if _geometry_override_signature(kind, meta.get(key)) != _geometry_override_signature(kind, replacement):
        meta[key] = copy.deepcopy(replacement)



def _validate_axis_receipt(session, order, workflow, source_receipt):
    if not isinstance(source_receipt, dict):
        return "axis_source_receipt_required"
    if source_receipt.get("workflow_revision") != _workflow_revision(workflow):
        return WORKFLOW_REVISION_CONFLICT
    current = capture_reparse_read_input(session, order)
    if source_receipt.get("input_digest") != _stable_json_hash(current) or source_receipt.get("configured_input_digest") != _stable_json_hash(current["configured_input"]):
        return "axis_source_input_changed"
    selected = source_receipt.get("selected_version_input")
    if selected is not None and not lock_selected_version_input(session, order.id, selected):
        return "axis_source_input_changed"
    if source_receipt.get("order_input_identity") != {key: current["order"].get(key) for key in ("facility_code", "week_code")} or source_receipt.get("selected_pdf_receipt") != capture_selected_pdf_receipt(session, order, selected) or not verify_selected_pdf_receipt(session, source_receipt.get("selected_pdf_receipt")):
        return "axis_source_input_changed"
    try:
        _get_order_service_module()._validate_geometry_source(source_receipt, source_receipt["selected_pdf_receipt"], current["configured_input"], source_receipt["order_input_identity"], session=session)
    except ValueError as exc:
        return str(exc)
    return None



def get_header_axis_review(order_id: str, *, document_id: str | None = None) -> tuple[dict[str, Any] | None, str | None]:
    with session_scope() as session:
        order, error = _get_order_or_error(session, order_id)
        if error:
            return None, error
        workflow = _get_workflow_readonly(session, order.id)
        if workflow is None:
            return None, "workflow_not_initialized"
        try:
            receipt, captured = _axis_source_receipt(session, order, workflow, document_id)
        except ValueError as exc:
            return None, str(exc)
    try:
        result = _get_order_service_module().build_hakodate_header_axis_review(order_id, source_receipt=receipt, start_input=captured)
        result["source_receipt"] = receipt
        return result, None
    except ValueError as exc:
        from src.services.ocr_row_recovery_service import failure_details
        details = failure_details(str(exc))
        if details and details["recovery_action"] == "review_or_edit_quad":
            return {"order_id": order_id, "status": "needs_correction", "source_receipt": receipt,
                    "error_detail": str(exc), "prerequisite_action": details["recovery_action"],
                    "guidance": {"message": details["error_user_message"]}}, None
        return None, str(exc)
    except Exception as exc:  # noqa: BLE001
        return {
            "order_id": order_id,
            "status": "error",
            "error": "header_axis_review_failed",
            "error_detail": str(exc),
        }, None



@workflow_command
def save_header_axis_review_decision(
    order_id: str,
    *,
    corrected_xs: object,
    coordinate_space: object,
    source_receipt: dict | None = None,
) -> tuple[dict[str, Any] | None, str | None]:
    if not isinstance(source_receipt, dict):
        return None, "axis_source_receipt_required"
    if not isinstance(corrected_xs, list) or len(corrected_xs) < 2:
        return None, "header_axis_xs_invalid"
    if not isinstance(coordinate_space, dict):
        return None, "header_axis_coordinate_space_invalid"
    try:
        width = int(coordinate_space.get("width"))
        height = int(coordinate_space.get("height"))
    except (TypeError, ValueError):
        return None, "header_axis_coordinate_space_invalid"
    normalized_xs: list[float] = []
    for raw in corrected_xs:
        try:
            x = float(raw)
        except (TypeError, ValueError):
            return None, "header_axis_xs_invalid"
        if not math.isfinite(x) or x < 0 or x > float(width):
            return None, "header_axis_xs_invalid"
        normalized_xs.append(x)
    if any(b <= a for a, b in zip(normalized_xs, normalized_xs[1:])):
        return None, "header_axis_xs_not_monotonic"
    with session_scope() as session:
        order, error = _get_order_or_error(session, order_id)
        if error:
            return None, error
        workflow = _get_or_create_workflow(session, order.id)
        receipt_error = _validate_axis_receipt(session, order, workflow, source_receipt)
        if receipt_error:
            return None, receipt_error
        meta = _workflow_meta(workflow)
        replacement = {
            "source_receipt": copy.deepcopy(source_receipt),
            "corrected_xs": normalized_xs,
            "coordinate_space": {"mode": "template_canvas", "width": width, "height": height},
            "source": "operator_header_axis_override",
            "created_at": _now().isoformat(),
        }
        try:
            _save_geometry_override(meta, kind="header_axis", replacement=replacement)
        except ValueError as exc:
            return None, str(exc)
        meta["latest_ocr_error"] = None
        _write_workflow_meta(workflow, meta)
        workflow.state = "context_confirmed"
        workflow.headline = "ヘッダー交点補正を保存しました。OCRを再実行できます"
        workflow.primary_action = "run_ocr"
        workflow.blockers_json = []
        workflow.warnings_json = []
        workflow.last_transition_at = _now()
        ocr_job_id = _normalize_id(meta.get("ocr_job_id"))
        ocr_job = session.get(OcrJob, ocr_job_id) if ocr_job_id else None
        revision_error = _finalize_workflow_mutation(session, workflow)
        if revision_error:
            return _serialize_workflow(workflow, ocr_job=ocr_job), revision_error
        return _serialize_workflow(workflow, ocr_job=ocr_job), None



def get_row_axis_review(order_id: str, *, document_id: str | None = None) -> tuple[dict[str, Any] | None, str | None]:
    with session_scope() as session:
        order, error = _get_order_or_error(session, order_id)
        if error:
            return None, error
        workflow = _get_workflow_readonly(session, order.id)
        if workflow is None:
            return None, "workflow_not_initialized"
        try:
            receipt, captured = _axis_source_receipt(session, order, workflow, document_id)
        except ValueError as exc:
            return None, str(exc)
    try:
        result = _get_order_service_module().build_hakodate_row_axis_review(order_id, source_receipt=receipt, start_input=captured)
        result["source_receipt"] = receipt
        return result, None
    except ValueError as exc:
        from src.services.ocr_row_recovery_service import failure_details
        details = failure_details(str(exc))
        if details and details["recovery_action"] == "review_or_edit_quad":
            return {"order_id": order_id, "status": "needs_correction", "source_receipt": receipt,
                    "error_detail": str(exc), "prerequisite_action": details["recovery_action"],
                    "guidance": {"message": details["error_user_message"]}}, None
        return None, str(exc)
    except Exception as exc:  # noqa: BLE001
        return {
            "order_id": order_id,
            "status": "error",
            "error": "row_axis_review_failed",
            "error_detail": str(exc),
        }, None



@workflow_command
def save_row_axis_review_decision(
    order_id: str,
    *,
    corrected_ys: object,
    coordinate_space: object,
    source_receipt: dict | None = None,
    body_day_boundary_indexes: object = None,
    day_labels: object = None,
) -> tuple[dict[str, Any] | None, str | None]:
    if not isinstance(source_receipt, dict):
        return None, "axis_source_receipt_required"
    from src.services import ocr_row_recovery_service as recovery
    authored = {"corrected_ys": corrected_ys, "coordinate_space": coordinate_space,
                "body_day_boundary_indexes": body_day_boundary_indexes, "day_labels": day_labels}
    try:
        recovery.coordinates(authored)
    except ValueError as exc:
        return None, str(exc)
    review, review_error = get_row_axis_review(
        order_id, document_id=(source_receipt.get("selected_pdf_receipt") or {}).get("document_id")
    )
    if review_error or not review or not review.get("calendar_days"):
        return None, review_error or "row_axis_calendar_source_unresolved"
    if coordinate_space != review.get("coordinate_space"):
        return None, "row_axis_canvas_changed"
    try:
        recovery.validate_days(authored, days=review["calendar_days"],
                               body_count=len(corrected_ys) - review["header_band_count"] - 1)
    except ValueError as exc:
        return None, str(exc)
    if not isinstance(corrected_ys, list) or len(corrected_ys) < 2:
        return None, "row_axis_ys_invalid"
    if not isinstance(coordinate_space, dict):
        return None, "row_axis_coordinate_space_invalid"
    try:
        width = int(coordinate_space.get("width"))
        height = int(coordinate_space.get("height"))
    except (TypeError, ValueError):
        return None, "row_axis_coordinate_space_invalid"
    normalized_ys: list[float] = []
    for raw in corrected_ys:
        try:
            y = float(raw)
        except (TypeError, ValueError):
            return None, "row_axis_ys_invalid"
        if y < 0 or y > float(height):
            return None, "row_axis_ys_invalid"
        normalized_ys.append(y)
    if any(b <= a for a, b in zip(normalized_ys, normalized_ys[1:])):
        return None, "row_axis_ys_not_monotonic"
    with session_scope() as session:
        order, error = _get_order_or_error(session, order_id)
        if error:
            return None, error
        workflow = _get_or_create_workflow(session, order.id)
        receipt_error = _validate_axis_receipt(session, order, workflow, source_receipt)
        if receipt_error:
            return None, receipt_error
        meta = _workflow_meta(workflow)
        replacement = {
            "source_receipt": copy.deepcopy(source_receipt),
            "corrected_ys": normalized_ys,
            "body_day_boundary_indexes": copy.deepcopy(body_day_boundary_indexes),
            "day_labels": copy.deepcopy(day_labels),
            "coordinate_space": {"mode": "template_canvas", "width": width, "height": height,
                "ruling_slant_version": review.get("coordinate_space", {}).get("ruling_slant_version")},
            "source": "operator_row_axis_override",
            "created_at": _now().isoformat(),
        }
        try:
            _save_geometry_override(meta, kind="row_axis", replacement=replacement)
        except ValueError as exc:
            return None, str(exc)
        meta["latest_ocr_error"] = None
        _write_workflow_meta(workflow, meta)
        workflow.state = "context_confirmed"
        workflow.headline = "行推定補正を保存しました。OCRを再実行できます"
        workflow.primary_action = "run_ocr"
        workflow.blockers_json = []
        workflow.warnings_json = []
        workflow.last_transition_at = _now()
        ocr_job_id = _normalize_id(meta.get("ocr_job_id"))
        ocr_job = session.get(OcrJob, ocr_job_id) if ocr_job_id else None
        revision_error = _finalize_workflow_mutation(session, workflow)
        if revision_error:
            return _serialize_workflow(workflow, ocr_job=ocr_job), revision_error
        return _serialize_workflow(workflow, ocr_job=ocr_job), None
