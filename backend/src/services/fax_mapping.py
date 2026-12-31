"""Approved printed layouts, independent of the effective week of a business template."""
from copy import deepcopy
from .canonical_facility_store import digest


def key_for(columns, proposal):
    return digest([columns, proposal["printed_facility"], proposal["observed"]])


def validate_mapping(columns, proposal, targets):
    paths = proposal["observed"]
    if (len(paths) < len(columns) and targets and all(type(i) is int for i in targets)
            and targets == omitted_placeholders(columns, proposal)):
        return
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


def register(master, columns, proposal, targets, order_id, *, adopt_headers=False):
    validate_mapping(columns, proposal, targets)
    if adopt_headers and (not proposal["facility_matches"] or targets != list(range(len(columns)))
            or any(col["role"] != "quantity" or col.get("diet_type") == "placeholder"
                   or path in proposal["registered"] for col, path, old in
                   zip(columns, proposal["observed"], proposal["registered"]) if path != old)):
        raise ValueError("fax_template_column_mapping_required")
    entry = entry_for(master, proposal["facility_id"])
    layouts = entry.setdefault("approved_fax_layouts", {})
    key = key_for(columns, proposal)
    layouts[key] = {"adopt_headers": adopt_headers, "targets": list(targets), "headers": proposal["observed"],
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


def resume_source(captured, pdf_hash):
    config = captured["configured_input"]
    return digest([pdf_hash, captured["selected_pdf_receipt"]["document_id"],
                   captured["order"]["week_code"], config["selected_authored_version"],
                   captured["physical_menu_entries"]])


def approved_reading(order_id, job_id, proposal_digest, metrics):
    # Reservation replaces the metrics on the same OCR job. Freeze the approved
    # reading with the workflow input before that row is reused.
    proposal = metrics.get("fax_template_proposal")
    reading = metrics.get("fax_pending_reading")
    if (not proposal or digest(proposal) != proposal_digest or not proposal.get("source")
            or not reading or digest(reading) != proposal.get("reading_digest")):
        raise ValueError("fax_saved_reading_required")
    return {"order_id": order_id, "job_id": job_id, "digest": proposal_digest,
            "proposal": deepcopy(proposal), "reading": deepcopy(reading)}


def resume_reading(order_id, reference, captured, pdf_hash):
    proposal = reference["proposal"]
    if (reference["order_id"] != order_id or digest(proposal) != reference["digest"]
            or proposal["source"] != resume_source(captured, pdf_hash)
            or digest(reference["reading"]) != proposal["reading_digest"]):
        raise ValueError("fax_template_order_changed")
    return {"reading": deepcopy(reference["reading"]), "pdf_sha256": pdf_hash,
            "usage": deepcopy(proposal["usage"]), "reused": True}


def approved_headers(columns, saved):
    from src.services.template_field_schema_service import canonical_field_name_from_template_column
    if not saved.get("adopt_headers"):
        return {}
    return {canonical_field_name_from_template_column(col, fallback_index=col.get("index")):
            " ＞ ".join(path) for col, path in zip(columns, saved["headers"])}


def omitted_placeholders(columns, proposal):
    """Only skip a registered non-business spacer, never a quantity column."""
    registered, observed = proposal["registered"], proposal["observed"]
    if len(columns) != len(registered) or len(registered) <= len(observed):
        return []
    remaining = [i for i, (column, path) in enumerate(zip(columns, registered))
                 if path or column.get("diet_type") != "placeholder"]
    if (not observed or [registered[i] for i in remaining] != observed
            or any(not path for path in observed) or len(set(map(tuple, observed))) != len(observed)):
        return []
    return remaining


def expand_placeholders(reading, targets, expected):
    mapped = deepcopy(reading)
    mapped["headers"] = deepcopy(expected)
    for row in mapped["rows"]:
        if len(row["cells"]) != len(targets):
            raise ValueError("fax_target_coverage_invalid")
        cells = [""] * len(expected)
        for target, raw in zip(targets, row["cells"]):
            cells[target] = raw
        row["cells"] = cells
    for event in mapped["exceptions"]:
        c = event["column"]
        if type(c) is not int or not 1 <= c <= len(targets):
            raise ValueError("fax_exception_position_invalid")
        event["column"] = targets[c-1] + 1
    return mapped
