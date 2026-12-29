"""Review an observed header change against the exact version and PDF used by OCR."""
import os
from src.services import fax_mapping, facility_master_service
from . import commands as state
from .geometry_review import _axis_source_receipt
from .projection import _workflow_has_downstream_lineage
from src.services import canonical_facility_store as master


@state.workflow_command
def approve(order_id, job_id, proposal_digest, targets, confirmed_facility, adopt_headers=False):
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
        if (not proposal.get("source") or not metrics.get("fax_pending_reading")
                or master.digest(metrics["fax_pending_reading"]) != proposal.get("reading_digest")):
            return None, "fax_saved_reading_required"
        if proposal["source"] != fax_mapping.resume_source(
                {**captured, "selected_pdf_receipt": receipt["selected_pdf_receipt"]}, proposal["pdf_sha256"]):
            return None, "fax_template_order_changed"
        from src.services.gemini_fax import physical_columns
        columns = physical_columns(authored["facility"]["fax_template"]["columns"])[3:]
        try:
            facility_master_service.mutate_master(proposal["master_revision"],
                lambda data: fax_mapping.register(data, columns, proposal, targets, order_id, adopt_headers=adopt_headers))
        except master.CanonicalStoreError as exc:
            return None, exc.detail["error"]
        except ValueError as exc:
            return None, str(exc)
        meta = state._workflow_meta(workflow)
        meta["fax_resume_pending"] = {"job_id": job_id, "digest": proposal_digest}
        state._write_workflow_meta(workflow, meta)
        session.flush()
        return {"revision": workflow.revision, "document_id": receipt["selected_pdf_receipt"]["document_id"],
                "rotation_degrees": metrics.get("fax_rotation_degrees")}, None
