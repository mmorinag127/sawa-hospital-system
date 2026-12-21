"""Resolve the template exclusively from the captured facility and policy."""
from typing import Any

from src.services.processing_rules import ProcessingRules


def captured_fax_template(item: dict[str, Any], facility_code: str) -> dict[str, Any]:
    template_id = (
        str(
            item.get("fax_template_id")
            or item.get("template_id")
            or item.get("resolved_template_id")
            or ""
        ).strip()
        or None
    )
    rules = ProcessingRules.captured(item.get("configured_input"), error="hakodate_captured_config_required")
    return rules.fax_template(facility_code, template_id)
