"""Approved printed layouts, independent of the effective week of a business template."""
from copy import deepcopy
from .canonical_facility_store import digest


def key_for(columns, proposal):
    return digest([columns, proposal["printed_facility"], proposal["observed"]])


def validate_mapping(columns, proposal, targets):
    paths = proposal["observed"]
    if (len(paths) != len(columns) or len(targets) != len(columns)
            or any(type(i) is not int for i in targets)
            or sorted(targets) != list(range(len(columns)))
            or any(not path or any(not isinstance(v,str) or not v.strip() for v in path) for path in paths)
            or len({tuple(path) for path in paths}) != len(paths)):
        raise ValueError("fax_template_column_mapping_required")
    for i, target in enumerate(targets):
        if i != target and (columns[i]["role"] != "quantity" or columns[target]["role"] != "quantity"
                or any(columns[k].get("diet_type") == "placeholder" for k in (i,target))):
            raise ValueError("fax_template_column_mapping_required")


def entry_for(master, facility_id):
    entries = [e for e in master["facilities"] if e["facility_id"] == facility_id]
    if len(entries) != 1:
        raise ValueError("fax_template_version_changed")
    return entries[0]


def register(master, columns, proposal, targets, order_id):
    validate_mapping(columns, proposal, targets)
    entry = entry_for(master, proposal["facility_id"])
    layouts = entry.setdefault("approved_fax_layouts", {})
    key = key_for(columns, proposal)
    layouts[key] = {"targets": list(targets), "headers": proposal["observed"],
                    "printed_facility": proposal["printed_facility"], "order_id": order_id,
                    "pdf_sha256": proposal["pdf_sha256"], "week": proposal["week_id"]}
    return master


def align(reading, targets, expected, name):
    mapped = deepcopy(reading)
    mapped["facility"] = name
    mapped["headers"] = expected
    for row in mapped["rows"]:
        original = row["cells"]
        row["cells"] = [original[targets.index(j)] for j in range(len(targets))]
    for event in mapped["exceptions"]:
        c = event["column"]
        if type(c) is not int or not 1 <= c <= len(targets):
            raise ValueError("fax_exception_position_invalid")
        event["column"] = targets[c-1]+1
    return mapped
