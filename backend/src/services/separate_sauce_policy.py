"""Approved facilities and per-serving portions for separately packed sauces."""

SEPARATE_SAUCE_FACILITIES = frozenset({"FAC00004", "FAC00014"})
SEPARATE_SAUCE_SPECS = {
    "豆腐ハンバーグ和風あん": ("豆腐ハンバーグ", "count", 2.0, "和風あん", "g", 40.0),
    "オムレツミートソース": ("オムレツ", "count", 1.0, "ミートソース", "g", 40.0),
    "オムレツの野菜あん": ("オムレツ", "count", 1.0, "野菜あん", "g", 40.0),
    "オムレツのカニ玉風": ("オムレツ", "count", 1.0, "カニ玉あん", "g", 40.0),
    "煮込みハンバーグ": ("ハンバーグ", "count", 1.0, "煮込みソース", "g", 40.0),
}


def separate_sauce_parts(menu_pattern):
    spec = SEPARATE_SAUCE_SPECS.get(menu_pattern)
    return {"main": spec[:3], "sauce": spec[3:]} if spec is not None else {}


def matches_serving_quantity(value, expected):
    return type(value) in (int, float) and float(value) == expected


def _is_valid_separate_sauce_spec(rule: dict) -> bool:
    if rule.get("match_type") != "exact":
        return False
    parts = separate_sauce_parts(rule.get("menu_pattern"))
    if not parts:
        return False
    for kind, (exp_name, exp_unit, exp_qty) in parts.items():
        part = rule.get(kind)
        if not isinstance(part, dict):
            return False
        if part.get("menu_name") != exp_name:
            return False
        if part.get("unit_type") != exp_unit:
            return False
        qty = part.get("qty_per_serving")
        if not matches_serving_quantity(qty, exp_qty):
            return False
    return True


def _is_allowed_separate_sauce_rule(rule: dict, facility_config: dict | None) -> bool:
    if (
        not isinstance(facility_config, dict)
        or facility_config.get("facility_id") not in SEPARATE_SAUCE_FACILITIES
    ):
        return False
    return _is_valid_separate_sauce_spec(rule)


def separate_sauce_matches_line(rule: dict, line: dict, facility_config: dict | None) -> bool:
    vals = [
        line[k] for k in ("facility_id", "facility") if k in line and line[k] is not None
    ]
    if isinstance(facility_config, dict) and "facility_id" in facility_config:
        vals.append(facility_config["facility_id"])
    if not vals or any(
        not isinstance(v, str) or v not in SEPARATE_SAUCE_FACILITIES
        for v in vals
    ):
        return False
    if len(set(vals)) != 1:
        return False
    if not _is_valid_separate_sauce_spec(rule):
        return False
    if rule.get("diet_types") and line.get("diet_type") not in rule["diet_types"]:
        return False
    return True
