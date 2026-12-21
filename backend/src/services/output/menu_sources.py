"""Capture and verify the exact menu sources used by an output operation."""
from __future__ import annotations

from .state import deepcopy, json, menu_rule_service, menu_service, order_service, session_scope


def _source_snapshot(value):
    from src.services.order_workflow_v2_service import _canonical_payload_json
    return json.loads(_canonical_payload_json(value))


def _capture_output_sources(week_value, facility_id):
    return _source_snapshot({
        "week": week_value,
        "facility": facility_id,
        "items": _collect_current_menu_items_for_week(week_value, facility_id),
        "entries": _collect_current_menu_entries_for_week(week_value, facility_id),
        "rules": menu_rule_service.list_active_rules(),
        "defaults": [],
    })


def _read_captured_menu_defaults(names, facility_id, sources=None):
    names = list(dict.fromkeys(names))
    if sources is not None:
        with session_scope() as session:
            values, revisions = menu_service.resolve_menu_defaults_in_session(session, names, facility_id)
        current = _source_snapshot(values)
    else:
        current = _source_snapshot(_resolve_current_menu_defaults(names, facility_id))
        revisions = []
    if sources is not None:
        for read in sources["defaults"]:
            for name in set(names).intersection(read["names"]):
                if read["values"].get(name) != current.get(name):
                    raise ValueError("bagging_source_changed")
            old_revisions = dict(read["revisions"])
            if any(identity in old_revisions and old_revisions[identity] != revision for identity, revision in revisions):
                raise ValueError("bagging_source_changed")
            if read["names"] == names:
                if read["values"] != current:
                    raise ValueError("bagging_source_changed")
                return deepcopy(read["values"])
        sources["defaults"].append({"names": names, "values": current, "revisions": _source_snapshot(revisions)})
    return current


def _validate_output_sources(sources):
    current = _capture_output_sources(sources["week"], sources["facility"])
    for key in ("items", "entries", "rules"):
        if current[key] != sources[key]:
            raise ValueError("bagging_source_changed")
    for read in sources["defaults"]:
        with session_scope() as session:
            values, revisions = menu_service.resolve_menu_defaults_in_session(session, read["names"], sources["facility"])
        if _source_snapshot(values) != read["values"] or _source_snapshot(revisions) != read["revisions"]:
            raise ValueError("bagging_source_changed")


def _collect_current_menu_items_for_week(week, facility):
    return order_service._collect_menu_items_for_week(week, facility)


def _collect_current_menu_entries_for_week(week, facility):
    return order_service._collect_menu_entries_for_week(week, facility)


def _resolve_current_menu_defaults(names, facility):
    return menu_service.resolve_menu_defaults(names, facility)
