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
