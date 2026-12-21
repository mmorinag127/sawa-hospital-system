"""Validate persisted menu import receipts without writing a monthly revision."""
from __future__ import annotations

from .state import Path, _MASTER_FIELDS, _normalize_menu_name, date, normalize_diet_type, re
from .parsing import _normalize_scope_override
from .master_resolution import _index_menu_master_resolutions, _validate_import_fields, _validate_import_resolution


def _validate_import_source(row):
    source = row.source_json
    required = {"file_uri", "filename", "content_sha256", "sheet_name", "scope_override", "diet_types", "media_type"}
    if (not isinstance(source, dict) or not required.issubset(source)
        or not isinstance(row.month_id, str) or not re.fullmatch(r"\d{4}-(0[1-9]|1[0-2])", row.month_id)):
        raise ValueError("saved original source is unresolved")
    for field in ("file_uri", "filename", "sheet_name", "media_type"):
        if not isinstance(source[field], str) or not source[field].strip():
            raise ValueError("saved original source is unresolved")
    if (Path(source["filename"]).name != source["filename"]
        or not isinstance(source["content_sha256"], str) or not re.fullmatch(r"[0-9a-f]{64}", source["content_sha256"])):
        raise ValueError("saved original source is unresolved")
    scope = source["scope_override"]
    if scope is not None and (not isinstance(scope, str) or not scope.strip() or _normalize_scope_override(scope) != scope):
        raise ValueError("saved original source scope is unresolved")
    diets = source["diet_types"]
    if diets is not None and (not isinstance(diets, list) or not diets or any(
        not isinstance(value, str) or not value.strip() or normalize_diet_type(value) != value for value in diets
    )):
        raise ValueError("saved original source food types are unresolved")


def _validate_import_review_nested(review):
    for item in review["items"]:
        if (not {"name", "unit_type", "temp_type", "_inferred_master_fields"}.issubset(item)
            or not isinstance(item["name"], str) or not item["name"].strip()):
            raise ValueError("saved item name is unresolved")
        _validate_import_fields(item)
        if "_inferred_master_fields" in item and (not isinstance(item["_inferred_master_fields"], list)
            or any(not isinstance(field, str) or field not in _MASTER_FIELDS for field in item["_inferred_master_fields"])):
            raise ValueError("saved inferred fields are unresolved")
    for entry in review["entries"]:
        if not {"menu_date", "daypart", "name", "category", "diet_type", "slot_index"}.issubset(entry):
            raise ValueError("saved entry fields are unresolved")
        if any(not isinstance(entry[key], str) or not entry[key].strip() for key in ("menu_date", "daypart", "name")):
            raise ValueError("saved entry identity is unresolved")
        try:
            if date.fromisoformat(entry["menu_date"]).isoformat() != entry["menu_date"]:
                raise ValueError("saved entry date is unresolved")
        except ValueError as error:
            raise ValueError("saved entry date is unresolved") from error
        if type(entry["slot_index"]) is not int or entry["slot_index"] < 0:
            raise ValueError("saved entry slot is unresolved")
        _validate_import_fields(entry)
    for name, plan in review["plans"].items():
        if not isinstance(name, str) or not name.strip() or not {"action", "seed_fields"}.issubset(plan):
            raise ValueError("saved plan fields are unresolved")
        if plan["action"] not in ("existing", "create", "update"):
            raise ValueError("saved plan action is unresolved")
        identity = "name" if plan["action"] == "create" else "menu_master_id"
        if not isinstance(plan.get(identity), str) or not plan[identity].strip():
            raise ValueError("saved plan identity is unresolved")
        _validate_import_fields(plan["seed_fields"])
        if plan["action"] == "create":
            _validate_import_resolution({**plan["seed_fields"], "action": "create", "name": plan["name"]})
    for issue in review["issues"]:
        required = {"source_name", "normalized_name", "issue_key", "reason", "suggested_patch", "candidates"}
        if not required.issubset(issue) or any(not isinstance(issue[key], str) or not issue[key].strip()
            for key in ("source_name", "normalized_name", "issue_key", "reason")):
            raise ValueError("saved issue identity is unresolved")
        _validate_import_fields(issue["suggested_patch"])
        if not {"name", "unit_type", "qty_per_serving", "temp_type", "daypart", "category", "bag_max_qty", "bag_max_unit", "condiments"}.issubset(issue["suggested_patch"]):
            raise ValueError("saved issue patch is unresolved")
        if not isinstance(issue["candidates"], list) or any(not isinstance(candidate, dict)
            or not isinstance(candidate.get("id"), str) or not candidate["id"]
            or not isinstance(candidate.get("name"), str) or not candidate["name"] for candidate in issue["candidates"]):
            raise ValueError("saved issue candidates are unresolved")
    for diff in review["master_diffs"]:
        if (not {"source_name", "current_master", "field_diffs"}.issubset(diff)
            or not isinstance(diff["source_name"], str) or not diff["source_name"].strip()):
            raise ValueError("saved master difference is unresolved")
        master = diff["current_master"]
        if (not isinstance(master, dict) or not {"id", "name", "normalized_name", "unit_type", "qty_per_serving"}.issubset(master)
            or any(not isinstance(master[key], str) or not master[key].strip() for key in ("id", "name", "normalized_name"))):
            raise ValueError("saved master identity is unresolved")
        _validate_import_fields(master)
        if not isinstance(diff["field_diffs"], list) or any(not isinstance(field, dict)
            or not {"field", "label", "monthly_value", "master_value"}.issubset(field)
            or field["field"] not in ("name", *_MASTER_FIELDS) or not isinstance(field["label"], str) for field in diff["field_diffs"]):
            raise ValueError("saved master fields are unresolved")
    if review["item_count"] != len(review["items"]):
        raise ValueError("saved item count is unresolved")
    item_names = {_normalize_menu_name(item["name"]) for item in review["items"]}
    planned = {_normalize_menu_name(name) for name in review["plans"]}
    unresolved = {_normalize_menu_name(issue["source_name"]) for issue in review["issues"]}
    if planned.intersection(unresolved) or planned.union(unresolved) != item_names:
        raise ValueError("saved plan/source coverage is unresolved")
    if any(_normalize_menu_name(entry["name"]) not in item_names for entry in review["entries"]):
        raise ValueError("saved entry/source coverage is unresolved")
    _index_menu_master_resolutions(review["resolutions"])


def _validate_import_receipt(row):
    _validate_import_source(row)
    if (not isinstance(row.id, str) or not row.id or not isinstance(row.state, str) or row.state not in {"review", "applied"}
        or not isinstance(row.revision, int) or isinstance(row.revision, bool) or row.revision < 1):
        raise ValueError("saved import identity is unresolved")
    review = row.review_json
    required = {"issues", "plans", "item_count", "master_diffs", "entries", "items", "scope_override", "resolutions", "input_snapshot"}
    if (not isinstance(review, dict) or not required.issubset(review)
        or review["scope_override"] != row.source_json["scope_override"]
        or not isinstance(review["item_count"], int) or isinstance(review["item_count"], bool) or review["item_count"] < 0
        or not isinstance(review["plans"], dict) or any(not isinstance(value, dict) for value in review["plans"].values())):
        raise ValueError("saved review is unresolved")
    for field in ("issues", "master_diffs", "entries", "items", "resolutions"):
        if not isinstance(review[field], list) or any(not isinstance(value, dict) for value in review[field]):
            raise ValueError("saved review is unresolved")
    _validate_import_review_nested(review)
    recorded = review["input_snapshot"]
    if (not isinstance(recorded, dict) or not {"revision", "digest"}.issubset(recorded)
        or not isinstance(recorded["revision"], int) or isinstance(recorded["revision"], bool) or recorded["revision"] < 1
        or not isinstance(recorded["digest"], str) or not re.fullmatch(r"[0-9a-f]{64}", recorded["digest"])):
        raise ValueError("saved review input is unresolved")
