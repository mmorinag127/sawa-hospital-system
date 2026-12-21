"""Resolve the template exclusively from the captured facility and policy."""
from typing import Any

from src.services import config_service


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
    captured = item.get("configured_input")
    if not isinstance(captured, dict) or not isinstance(captured.get("facility"), dict) or not isinstance(captured.get("policy"), dict):
        raise ValueError("hakodate_captured_config_required")
    facility_config = dict(captured["facility"])
    if facility_config.get("facility_id") != facility_code:
        raise ValueError("hakodate_captured_facility_mismatch")
    config_service._validate_authored_facility_config(facility_config, template_id)
    page = facility_config["fax_template"].get("page")
    if type(page) is not int or page <= 0:
        raise ValueError("geometry_template_page_required")
    return facility_config["fax_template"]
