"""State, evidence ownership and sealed output contracts on synthetic inputs."""
from copy import deepcopy
from types import SimpleNamespace

import pytest

from src.services.order_flow import OrderSource, phase, present
from src.services.order_snapshot import _canonical_payload_digest, confirmed_output
from src.services.processing_rules import ProcessingRules
from tests.contract.test_orders_ocr_sheet_history_api import history_case  # noqa: F401


@pytest.mark.parametrize("state,step,scope", [
    ("uploaded", 1, "summary"), ("ocr_running", 1, "summary"),
    ("ocr_completed", 2, "ocr"), ("ocr_selected", 3, "sheet"),
    ("sheet_saved", 4, "output"), ("bagging_ready", 4, "output"),
    ("output_review", 4, "output"), ("confirmed", 4, "output"),
    ("saved_sheet_template_mismatch", 1, "summary"),
])
def test_display_contract(state, step, scope):
    payload = present({"state": state})
    assert payload["navigation"] == {"step": step, "scope": scope}
    assert phase(state).confirmed == (state == "confirmed")


def test_saved_order_navigation_and_lineage_follow_same_receipt(history_case, monkeypatch):
    from src.services.workflow_display_read_service import get_display
    case = history_case()
    result = case.produce(cell_values="5")
    case.save(result["sheet"])
    from src.services.workflow_display_read_service import workflow
    from unittest.mock import Mock
    resolve = Mock(wraps=workflow._canonical_workflow_v2_state)
    monkeypatch.setattr(workflow, "_canonical_workflow_v2_state", resolve)
    with case.readonly():
        display, error = get_display(case.id, scope="initial")
    resolve.assert_called_once()
    assert error is None
    assert display["display_scope"] == "output"
    assert display["workflow"]["navigation"] == {"step": 4, "scope": "output"}
    for key in ("selected_ocr_result_id", "saved_sheet_id"):
        assert display["artifact_lineage"][key] == display["workflow"][key]
        assert display["workflow"][key]


def test_other_order_draft_never_used():
    row = SimpleNamespace(order_id="A", draft_id="draft", evidence_run_id="e", confirmed_snapshot_id=None)
    with pytest.raises(ValueError, match="workflow_order_mismatch"):
        OrderSource.selected("B", row)
    source = OrderSource.selected("A", row)
    assert source.draft(SimpleNamespace(get=lambda *_: SimpleNamespace(order_id="B"))) is None


def test_snapshot_is_the_source_after_confirmation_and_mismatch_stops():
    candidate = {"output_lines": [{"quantity_corrected": 0}, {"quantity_corrected": "?"}]}
    sealed = deepcopy(candidate)
    payload = {"bagging_result": {"materialization_candidate": sealed}}
    snapshot = SimpleNamespace(snapshot_json=payload, snapshot_digest=_canonical_payload_digest(payload))
    assert confirmed_output(snapshot, candidate) is sealed
    candidate["output_lines"][0]["quantity_corrected"] = 1
    with pytest.raises(ValueError, match="candidate mismatch"):
        confirmed_output(snapshot, candidate)
    sealed["output_lines"][0]["quantity_corrected"] = 1
    with pytest.raises(ValueError, match="receipt mismatch"):
        confirmed_output(snapshot, candidate)


@pytest.mark.parametrize("bad", [None, {}, {"policy": {}}, {"facility": {}, "policy": None}])
def test_no_substitute_for_missing_processing_rules(bad):
    with pytest.raises(ValueError, match="missing"):
        ProcessingRules.captured(bad, error="missing")


def test_daily_profiles_keep_independent_template_names_and_csv_staff_rule():
    from src.services.output.state import (
        DAILY_DELIVERY_SHEET_BY_FACILITY_ID as delivery,
        DAILY_LABEL_SHEET_BY_FACILITY_ID as labels,
        STAFF_SEPARATED_CSV,
    )
    assert delivery["FAC00014"] == "さくら"
    assert labels["FAC00014"] == "湘南さくら病院"
    assert STAFF_SEPARATED_CSV == {"FAC00014"}
    assert delivery["FAC00008"] == "佐古"
    assert labels["FAC00008"] == "佐古グループホーム"


def test_template_positions_keep_authored_priority_and_grid_aliases():
    from src.services.hakodate_template_input import data_row_count, header_row_count, slot_columns
    template = {"hakodate_header_rows": 1, "grid_header_rows": 2, "grid_row_edges": [0, 1, 2, 3],
                "grid_columns": [{"index": 4}], "columns": [{"index": 3}]}
    assert header_row_count(template) == 1
    assert data_row_count(template) == 2
    assert slot_columns(template) == [{"index": 3}]
    del template["columns"]
    assert slot_columns(template) == [{"index": 4}]
    assert data_row_count({"data_row_count": 7}, [{}]) == 7


def test_captured_rules_preserve_explicit_zero_and_bag_dimensions():
    from src.services.processing_rules import bag_group_fields, zero_as_empty
    rules = ProcessingRules.captured({
        "facility": {"packaging_policy": {"split_key": ["area_id", "diet_type"]}},
        "policy": {"quantity_rules": {"zero_as_empty": False}},
    }, error="missing")
    assert zero_as_empty(rules.quantities) is False
    assert bag_group_fields(rules.packaging) == ["area_id", "diet_type"]


def test_recover_only_complete_legacy_artifacts_without_writing():
    from src.services.workflow_v2.legacy_read import recovered_state
    source = OrderSource("A", "e", "d", None)
    meta = {"output_bundle_id": "o", "bagging_result_id": "b", "bagging_result": {}}
    before = deepcopy(meta)
    assert recovered_state(source, meta, confirmed_id=None, context_ready=True, previous="apply_ready") == "bagging_ready"
    assert meta == before
