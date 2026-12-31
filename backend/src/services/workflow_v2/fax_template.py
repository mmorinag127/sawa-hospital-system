"""Review an observed header change against the exact version and PDF used by OCR."""
import os
from src.services import fax_mapping, facility_master_service
from . import commands as state
from .geometry_review import _axis_source_receipt
from .projection import _workflow_has_downstream_lineage
from src.services import canonical_facility_store as master


@state.workflow_command
def approve(order_id, job_id, proposal_digest, targets, confirmed_facility, adopt_headers=False, order_only=False):
    if not os.environ.get("FACILITY_MASTER_URI", "").startswith("gs://sawahospitalsystem-stg-templates/"):
        return None, "fax_master_outside_staging"
    with state.session_scope() as session:
        order, error = state._get_order_or_error(session, order_id)
        if error:
            return None, error
        workflow = state._get_workflow(session, order_id)
        if (not workflow or state._workflow_meta(workflow).get("ocr_job_id") != job_id
                or _workflow_has_downstream_lineage(workflow)):
            return None, "fax_template_order_changed"
        job = session.get(state.OcrJob, job_id)
        if not job or job.order_id != order_id or job.status != "failed":
            return None, "fax_template_job_changed"
        metrics = job.metrics or {}
        proposal = metrics.get("fax_template_proposal")
        if not proposal or master.digest(proposal) != proposal_digest:
            return None, "fax_template_proposal_changed"
        receipt, captured = _axis_source_receipt(session, order, workflow, metrics.get("selected_document_id"))
        from src.services.gemini_fax import require_verification_source
        try:
            require_verification_source(receipt["selected_pdf_receipt"])
        except ValueError as exc:
            return None, str(exc)
        authored = captured["configured_input"]["selected_authored_version"]
        if (receipt["selected_pdf_receipt"]["sha256"] != proposal["pdf_sha256"]
                or authored["version_id"] != proposal["version_id"] or order.week_code != proposal["week_id"]
                or order.facility_code != proposal["facility_id"]):
            return None, "fax_template_order_changed"
        if confirmed_facility != order.facility_code:
            return None, "fax_facility_review_required"
        try:
            pending = fax_mapping.approved_reading(order_id, job_id, proposal_digest, metrics)
        except ValueError as exc:
            return None, str(exc)
        if proposal["source"] != fax_mapping.resume_source(
                {**captured, "selected_pdf_receipt": receipt["selected_pdf_receipt"]}, proposal["pdf_sha256"]):
            return None, "fax_template_order_changed"
        from src.services.gemini_fax import physical_columns
        columns = physical_columns(authored["facility"]["fax_template"]["columns"])[3:]
        if order_only:
            layout = fax_mapping.order_layout(columns, proposal, master.read_snapshot().master, order.facility_code)
            if not layout or targets != layout["targets"] or adopt_headers:
                return None, "fax_template_order_changed"
        else:
            try:
                facility_master_service.mutate_master(proposal["master_revision"],
                    lambda data: fax_mapping.register(data, columns, proposal, targets, order_id, adopt_headers=adopt_headers))
            except master.CanonicalStoreError as exc:
                return None, exc.detail["error"]
            except ValueError as exc:
                return None, str(exc)
        meta = state._workflow_meta(workflow)
        meta["fax_resume_pending"] = pending
        state._write_workflow_meta(workflow, meta)
        session.flush()
        return {"revision": workflow.revision, "document_id": receipt["selected_pdf_receipt"]["document_id"],
                "rotation_degrees": metrics.get("fax_rotation_degrees")}, None


def _mappings(registered, observed):
    """Try exact paths, then unique nested paths. Never infer a diet from its position."""
    if not registered or len(registered) != len(observed) or not all(registered):
        return
    observed = [["備考"] if x == ["備考欄"] else x for x in observed]
    registered = [["備考"] if x == ["備考欄"] else x for x in registered]
    seen = set()
    if all(path[-len(old):] == old for old, path in zip(registered, observed)):
        identity = tuple(range(len(registered)))
        seen.add(identity)
        yield list(identity)
    for mode in ("exact", "nested", "joined"):
        targets = []
        for path in observed:
            matches = [i for i, old in enumerate(registered) if path == old
                       or (mode == "nested" and path[-len(old):] == old)
                       or (mode == "joined" and len(old) == len(path) == 2
                           and old[0] == path[0] and old[1] == "".join(path))]
            if len(matches) != 1:
                break
            targets.append(matches[0])
        if len(set(targets)) == len(registered) and tuple(targets) not in seen:
            seen.add(tuple(targets))
            yield targets


def _simulate(order, captured, proposal, reading, targets, layout=None):
    from copy import deepcopy
    from src.services import gemini_fax, hakodate_target_plan, order_service
    from .materialization import _build_bag_rows_for_candidate, _build_order_payload_for_outputs
    from src.services.output import delivery, labels
    from src.services.processing_rules import ProcessingRules

    source = deepcopy(captured)
    config = source["configured_input"]
    facility = config["facility"]
    columns = gemini_fax.physical_columns(facility["fax_template"]["columns"])
    fax_mapping.validate_mapping(columns[3:], proposal, targets)
    if len(targets) < len(columns)-3:
        reading = fax_mapping.expand_placeholders(reading, targets, proposal["registered"])
        targets = list(range(len(columns)-3))
    paths = proposal["registered"]
    if layout and layout["adopt_headers"]:
        paths = layout["headers"]
        for col, path in zip(columns[3:], paths, strict=True):
            col["approved_fax_path"] = path
    mapped = fax_mapping.align(reading, targets, paths, facility["facility_name"])
    entries = source["physical_menu_entries"]
    plan = hakodate_target_plan.capture_original_target_plan(
        configured_input=config, physical_menu_entries=entries, week_code=order.week_code)
    base, error = order_service._build_hakodate_weekly_menu_base_sheet(order.id, processing_read_input=source)
    if error:
        raise ValueError(error)
    from src.services.gemini_fax_layout import measure
    from src.services.storage_service import load_selected_pdf_bytes
    receipt = source["selected_pdf_receipt"]
    pdf = load_selected_pdf_bytes(receipt["storage_uri"], receipt)
    measure(pdf, 1, base, columns, {"rotation": source["rotation"]})
    result = gemini_fax.project(mapped, entries, columns, plan, base, [facility["facility_name"]])
    if result["status"] != "review_required":
        raise ValueError("fax_template_changed")
    if layout and layout["adopt_headers"]:
        labels_by_field = fax_mapping.approved_headers(columns[3:], layout)
        sheet = result["sheet"]
        sheet["header"] = [labels_by_field.get(field, value) for field, value in zip(sheet["fields"], sheet["header"], strict=True)]
    candidate = order_service._build_materialization_candidate_from_draft_record(
        order.id, draft_record={"draft_sheet_json": result["sheet"]}, facility_id=order.facility_code,
        existing_week_code=order.week_code, received_at=order.received_at,
        configured_input=config, synchronous_write_input=source)
    if candidate.get("error"):
        raise ValueError(candidate["error"])
    detached = state.Order(id=order.id, facility_code=order.facility_code, week_code=order.week_code,
                           received_at=order.received_at, status=order.status)
    bags = _build_bag_rows_for_candidate(order=detached, lines=candidate["lines"], materialization_candidate=candidate)
    rules = ProcessingRules.captured(config, error="fax_config_missing")
    from src.services.output import bagging
    from src.services import menu_service
    label_config = bagging._label_config_with_receipt(facility, candidate.get("label_comparison"))
    bags = bagging._apply_daily_label_facility_rules_to_bags(bags, label_config, order.facility_code)
    label_rows, _, _ = labels._build_label_rows(bags, rules.labels, facility["facility_name"])
    payload = _build_order_payload_for_outputs(order=detached, lines=candidate["output_lines"])
    menu = [{"date": e["menu_date"], "daypart": e["daypart_key"], "menu_name": e["name"],
             "source": "monthly_menu"} for e in entries]
    defaults = menu_service.resolve_menu_defaults([e["menu_name"] for e in menu], order.facility_code)
    notes = delivery._build_delivery_rows_for_bundle(payload, labels._resolve_captured_invoice_template(facility), rules.quantities,
        facility, {"entries": menu, "entry_defaults": defaults}, allow_ocr_menu_meta=True)
    if not bags or not label_rows or not notes:
        raise ValueError("fax_output_incomplete")
    return dict(rows=len(entries), lines=len(candidate["lines"]), bags=len(bags), labels=len(label_rows), notes=len(notes))


def preview(order_id):
    from src.services.storage_service import verify_selected_pdf_source
    from src.services.output.menu_projection import AccessoryAmountMissing
    with state.session_scope() as session:
        order = session.get(state.Order, order_id)
        workflow = state._get_workflow_readonly(session, order_id)
        if not order or not workflow or workflow.state != "ocr_failed" or _workflow_has_downstream_lineage(workflow):
            raise ValueError("fax_template_order_changed")
        job = session.get(state.OcrJob, state._workflow_meta(workflow).get("ocr_job_id"))
        if not job or job.status != "failed" or job.order_id != order_id:
            raise ValueError("fax_template_job_changed")
        metrics = job.metrics or {}
        proposal = metrics.get("fax_template_proposal")
        if not proposal:
            raise ValueError("fax_saved_reading_required")
        digest = master.digest(proposal)
        pending = fax_mapping.approved_reading(order_id, job.id, digest, metrics)
        from src.services.workflow_attempt_guard_service import _order_execution_input, capture_selected_pdf_receipt
        captured = _order_execution_input(session, order)
        pdf = capture_selected_pdf_receipt(session, order, input_reference=order.document_uri)
        if (pdf["sha256"] != proposal["pdf_sha256"] or order.facility_code != proposal["facility_id"]
                or order.week_code != proposal["week_id"] or pdf["document_id"] != order.current_document_id):
            raise ValueError("fax_template_order_changed")
        verify_selected_pdf_source(pdf)
        source = dict(captured, selected_pdf_receipt=pdf)
        reading = fax_mapping.resume_reading(order_id, pending, source, pdf["sha256"])["reading"]
        if reading["facility"] != proposal["printed_facility"]:
            raise ValueError("fax_facility_changed")
        info = dict(registered=proposal["registered"], observed=proposal["observed"],
                    printed=proposal["printed_facility"], facility=proposal["registered_facility"],
                    revision=workflow.revision, job_id=job.id, proposal_digest=digest, confirmed_facility=order.facility_code)
        reason = "列数または見出しの意味が異なります。原本と変更案を確認してください。"
        from src.services.gemini_fax import physical_columns
        source["rotation"] = metrics.get("fax_rotation_degrees") or 0
        columns = physical_columns(source["configured_input"]["facility"]["fax_template"]["columns"])[3:]
        layout = fax_mapping.order_layout(columns, proposal, master.read_snapshot().master, order.facility_code)
        info["order_only"] = bool(layout)
        spacer = layout["targets"] if layout else fax_mapping.omitted_placeholders(columns, proposal)
        options = [spacer] if spacer else _mappings(info["registered"], info["observed"])
        for targets in options:
            try:
                counts = _simulate(order, source, proposal, reading, targets, layout)
            except ValueError as exc:
                reason = "仮の列対応でシートまたは帳票を作成できません。注文画面で確認してください。"
                cause = exc.__cause__
                if isinstance(cause, AccessoryAmountMissing):
                    reason = f"{cause.day}「{cause.menu}」の分量・単位を献立マスタで確認し、一覧を更新してください。"
                elif str(exc) in ("sheet_quantity_review_required", "sheet_ocr_review_required"):
                    reason = "数量の確認が必要です。注文画面で原本と数量を確認してください。"
                continue
            return dict(info, targets=targets, counts=counts)
        return dict(info, reason=reason)
