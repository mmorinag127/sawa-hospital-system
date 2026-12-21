"""Facility and policy captured for one order. No lookup of mutable defaults."""
from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class ProcessingRules:
    facility: dict
    policy: dict

    @classmethod
    def captured(cls, source, *, error):
        if not isinstance(source, dict):
            raise ValueError(error)
        facility, policy = source.get("facility"), source.get("policy")
        if not isinstance(facility, dict) or not isinstance(policy, dict):
            raise ValueError(error)
        return cls(facility, policy)

    @property
    def quantities(self):
        return self.policy.get("quantity_rules", {})

    @property
    def packaging(self):
        return self.facility.get("packaging_policy", {})

    @property
    def labels(self):
        return self.facility.get("label_profile", {})

    def fax_template(self, facility_id, template_id):
        from src.services.config_service import _validate_authored_facility_config
        facility = dict(self.facility)
        if facility.get("facility_id") != facility_id:
            raise ValueError("hakodate_captured_facility_mismatch")
        _validate_authored_facility_config(facility, template_id)
        template = facility["fax_template"]
        if type(template.get("page")) is not int or template["page"] <= 0:
            raise ValueError("geometry_template_page_required")
        return template


def zero_as_empty(quantity_rules):
    """Use the same captured zero policy for grouping, totals and delivery."""
    return quantity_rules.get("zero_as_empty", True)


def bag_group_fields(packaging_policy):
    return packaging_policy.get(
        "split_key",
        ("facility", "date", "daypart", "menu_name", "diet_type", "area_id", "bag_type"),
    )
