from copy import deepcopy
import json
import re

import pytest

from src.maintenance import formal_migration_schema as schema


@pytest.mark.parametrize("table, constraint", [
    ("facility_template_versions", "ck_facility_template_versions_status"),
    ("menu_editor_revision_column_ownership", "ck_menu_editor_revision_column_ownership_value"),
])
def test_restored_casts_preserve_catalog(table, constraint):
    contract = json.loads(schema.CONTRACT.read_text())
    reviewed = contract["shapes"][contract["revisions"]["postgresql"]["0039"]["tables"][table]]
    restored = deepcopy(reviewed)
    check = next(item for item in restored["checks"] if item["name"] == constraint)
    check["sqltext"] = re.sub(
        r"('[^']+'::character varying)", r"\1::text", check["sqltext"]
    ).replace("]::text[]", "]")
    native = next(item for item in restored["native"] if item.get("constraint_name") == constraint)
    native["definition"] = re.sub(
        r"('[^']+'::character varying)", r"(\1)::text", native["definition"]
    ).replace("((ARRAY[", "(ARRAY[").replace("])::text[]", "]")
    normalize = schema._normalize_reflected_catalog_aliases
    assert normalize(restored, "postgresql") == normalize(reviewed, "postgresql")
    check["sqltext"] = re.sub(r"'[^']+'", "'unexpected'", check["sqltext"], count=1)
    assert normalize(restored, "postgresql") != normalize(reviewed, "postgresql")


def test_restored_projection_checks_all_but_exact_restore_path():
    contract = json.loads(schema.CONTRACT.read_text())
    reviewed = contract["shapes"][contract["revisions"]["postgresql"]["0039"]["tables"]["ocr_jobs"]]
    restored = deepcopy(reviewed)
    function = next(item["display_projection_function"] for item in restored["native"]
                    if item.get("display_projection_function", {}).get("proname") == "sawa_ocr_display_projection_v2")
    original = function["definition"]
    path = " SET search_path TO 'pg_catalog', 'public', 'pg_temp'\n"
    function["definition"] = original.replace("AS $function$\n", path + "AS $function$\n", 1)
    normalize = schema._normalize_reflected_catalog_aliases
    assert normalize(restored, "postgresql") == normalize(reviewed, "postgresql")
    accepted = function["definition"]
    function["definition"] = accepted.replace("'public'", "'other'", 1)
    assert normalize(restored, "postgresql") != normalize(reviewed, "postgresql")
    function["definition"] = accepted.replace("AS $function$\n", "AS $function$\n-- changed body\n", 1)
    assert normalize(restored, "postgresql") != normalize(reviewed, "postgresql")


def shapes():
    contract = json.loads(schema.CONTRACT.read_text())
    reviewed = contract["shapes"][contract["revisions"]["postgresql"]["0036"]["tables"]["user_system_access"]]
    restored = deepcopy(reviewed)
    for check in restored["checks"]:
        check["sqltext"] = "system_key::text = ANY (ARRAY['hospital'::character varying::text, 'shift'::character varying::text, 'school-lunch'::character varying::text])"
    for item in restored["native"]:
        if item.get("constraint_name") == "ck_user_system_access_system_key":
            item["definition"] = "CHECK (((system_key)::text = ANY (ARRAY[('hospital'::character varying)::text, ('shift'::character varying)::text, ('school-lunch'::character varying)::text])))"
    return reviewed, restored


def test_dump_restored_check_has_exact_reviewed_semantics():
    reviewed, restored = shapes()
    assert schema._normalize_reflected_catalog_aliases(restored, "postgresql") == schema._normalize_reflected_catalog_aliases(reviewed, "postgresql")


def test_other_role_values_and_constraint_flags_remain_incompatible():
    reviewed, restored = shapes()
    expected = schema._normalize_reflected_catalog_aliases(reviewed, "postgresql")
    for field in ("checks", "native"):
        altered = deepcopy(restored)
        for item in altered[field]:
            key = "sqltext" if field == "checks" else "definition"
            if key in item:
                item[key] = item[key].replace("school-lunch", "admin")
        assert schema._normalize_reflected_catalog_aliases(altered, "postgresql") != expected
    altered = deepcopy(restored)
    for item in altered["native"]:
        if item.get("constraint_name") == "ck_user_system_access_system_key":
            item["convalidated"] = False
    assert schema._normalize_reflected_catalog_aliases(altered, "postgresql") != expected
