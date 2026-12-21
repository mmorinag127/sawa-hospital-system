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


def test_saved_order_navigation_and_lineage_follow_same_receipt(history_case):
    from src.services.workflow_display_read_service import get_display
    case = history_case()
    result = case.produce(cell_values="5")
    case.save(result["sheet"])
    with case.readonly():
        display, error = get_display(case.id, scope="initial")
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
