"""Canonical values shared by order confirmation and output validation."""
import hashlib
import json
from datetime import date, datetime
from typing import Any

from src.models.order import OrderLine


def _canonical_payload_json(payload: object) -> str:
    def supported_date(value):
        if type(value) in (date, datetime):
            return value.isoformat()
        raise TypeError(f"Unsupported canonical payload type: {type(value).__name__}")

    return json.dumps(payload, ensure_ascii=False, sort_keys=True, default=supported_date, allow_nan=False)



def _canonical_payload_digest(payload: object) -> str:
    return hashlib.sha256(_canonical_payload_json(payload).encode("utf-8")).hexdigest()



def _serialize_materialized_order_line(line: OrderLine) -> dict[str, Any]:
    return {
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
        "line_digest": line.line_digest,
    }


def confirmation_payload(order, workflow, draft, template_version_id, bagging_result,
                         output_bundle, materialization_candidate, materialized_lines):
    """The same persisted format is consumed by every confirmed output."""
    return {
        "source": "workflow_v2",
        "order_id": order.id,
        "template_version_id": template_version_id,
        "selected_ocr_result_id": workflow.evidence_run_id,
        "saved_sheet_id": draft.id,
        "saved_sheet": draft.draft_sheet_json if isinstance(draft.draft_sheet_json, dict) else {},
        "bagging_result": bagging_result,
        "output_bundle": output_bundle,
        "materialization_candidate": materialization_candidate,
        "order_lines": [_serialize_materialized_order_line(line) for line in materialized_lines],
    }

def confirmed_output(snapshot, candidate):
    """Use only the sealed bagging input after matching the current acceptance receipt."""
    from src.services.workflow_attempt_guard_service import snapshots_equal
    payload = snapshot.snapshot_json
    if not isinstance(payload, dict) or snapshot.snapshot_digest != _canonical_payload_digest(payload):
        raise ValueError("output original confirmed receipt mismatch")
    bagging = payload.get("bagging_result")
    sealed = bagging.get("materialization_candidate") if isinstance(bagging, dict) else None
    if not isinstance(sealed, dict) or not snapshots_equal(sealed, candidate):
        raise ValueError("output original confirmed candidate mismatch")
    return sealed
