"""Quantity contents never block the editable sheet; source integrity still does."""
from copy import deepcopy

import pytest

from src.db import session_scope
from src.models.order_workflow_state import OrderWorkflowState
from src.models.ocr_job import OcrJob
from src.models.order_ocr_evidence_run import OrderOcrEvidenceRun
from src.services import hakodate_ocr_evidence_service as evidence
from src.services import order_service, order_workflow_v2_service as workflow
from test_recognition_review_acceptance import reviewed_order, snapshot
from test_hakodate_raw_authority import run


@pytest.mark.parametrize("raw", ["-", "--", "I", "26", "", "０１", "2?", "-1"])
@pytest.mark.parametrize("score", [0.0, 0.01, 0.9])
def test_quantity_raw_content_and_score_do_not_require_review(monkeypatch, raw, score):
    source = run(monkeypatch, raw, score, white=True)
    assert source["resolution_state"] == "resolved"
    assert source["resolved_value"] == raw
    assert evidence.validate_ocr_quantity_source({"raw_text": raw,
        "engine_metadata": {"recognizer_output": source}}) == raw


@pytest.mark.parametrize("reviewed_order", [None, "numeric", "empty"], indirect=True)
@pytest.mark.parametrize("sealed_manifest", [True, False])
def test_historic_content_rejection_builds_editable_sheet_without_acceptance(reviewed_order, sealed_manifest):
    identity, evidence_id, review, engine = reviewed_order
    if not sealed_manifest:
        with session_scope() as session:
            row = session.get(OrderOcrEvidenceRun, evidence_id)
            row.artifact_manifest_json = {key: value for key, value in row.artifact_manifest_json.items()
                                          if key != "original_hakodate_source"}
    original = deepcopy(snapshot(engine)["order_ocr_evidence_runs"])
    with session_scope() as session:
        revision = session.get(OrderWorkflowState, identity).revision
        job = session.get(OcrJob, "review-job")
        job.error_message = "evidence_unusable"
        job.metrics = {**job.metrics, "result_state": "review_required",
                       "recovery_action": "review_recognition_cells", "evidence_run_id": evidence_id}
        serialized = workflow._serialize_ocr_job(job, session=session)
        assert serialized["status"] == "failed"  # Actual execution history remains immutable.
        assert serialized["quantity_content_editable"] is True
    selected, error = workflow.select_ocr_result(identity, evidence_id, expected_revision=revision)
    assert error is None, error
    assert selected["state"] == "ocr_selected"
    result, error = workflow.build_sheet_from_selected_ocr(identity)
    assert error is None, error
    assert result["blockers"] == []
    sheet = result["sheet"]
    assert "legacy_quantity_basis" not in result
    with_basis, error = workflow.build_sheet_from_selected_ocr(identity, include_legacy_quantity_basis=True)
    assert error is None, error
    legacy = with_basis.pop("legacy_quantity_basis")
    # The two response shapes have distinct projection identities.
    regular_token = bytes.fromhex(result.pop("projection_token"))
    legacy_token = bytes.fromhex(with_basis.pop("projection_token"))
    assert len(regular_token) == len(legacy_token) == 32
    assert regular_token != legacy_token
    assert with_basis == result
    quantity_columns = [index for index, field in enumerate(sheet["fields"]) if field.startswith("qty.")]
    raw = review["review_cells"][0]["raw_text"]
    from src.services.sheet_quantity_value_service import editable_sheet, numeric_value
    assert editable_sheet(legacy) == sheet
    if raw and numeric_value(raw) is None:
        assert raw in [row[index] for row in legacy["rows"] for index in quantity_columns]
        assert raw in [item['raw_text'] for item in sheet['quantity_ocr_review']]
        assert all(numeric_value(row[index]) is not None or row[index]==''
                   for row in sheet['rows'] for index in quantity_columns)
    else:
        assert raw in [row[index] for row in sheet["rows"] for index in quantity_columns]
    saved, error = workflow.save_sheet(order_id=identity, sheet=sheet, edited_by="component-operator",
                                      expected_revision=selected["revision"])
    assert error is None, error
    reread, error = workflow.get_saved_sheet(identity)
    assert error is None
    assert reread["sheet"]["rows"] == sheet["rows"]
    raw_surface, error = order_service.get_ocr_sheet(identity)
    assert error is None, error
    assert raw_surface["rows"] == sheet["rows"]
    raw_workflow, error = workflow.get_workflow_readonly(identity)
    assert error is None and raw_workflow["state"] == "sheet_saved"
    edited = deepcopy(sheet)
    edited["rows"][0][quantity_columns[0]] = "13"
    current, error = workflow.get_workflow_readonly(identity)
    assert error is None
    saved, error = workflow.save_sheet(order_id=identity, sheet=edited, edited_by="component-operator",
                                      expected_revision=current["revision"])
    assert error is None, error
    reread, error = workflow.get_saved_sheet(identity)
    assert error is None
    assert reread["sheet"]["rows"][0][quantity_columns[0]] == "13"
    refreshed, error = workflow.get_workflow_readonly(identity)
    assert error is None and refreshed["state"] == "sheet_saved"
    draft = order_service.get_latest_sheet_draft(identity, backfill_from_revision=False)
    assert draft["draft_sheet_json"]["rows"] == edited["rows"]
    ocr_sheet, error = order_service.get_ocr_sheet(identity)
    assert error is None, error
    assert ocr_sheet["rows"] == edited["rows"]
    assert snapshot(engine)["order_ocr_evidence_runs"] == original


def test_quantity_source_identity_still_blocks_substitution():
    with pytest.raises(ValueError, match="source_conflict"):
        evidence.validate_ocr_quantity_source({"raw_text": "1", "engine_metadata": {
            "recognizer_output": {"recognizer_raw_text": "--"}}})


def test_assigned_empty_quantity_is_not_a_content_error():
    assert evidence.validate_assigned_ocr_quantity({
        "assignment_state": "assigned", "assigned_value": "", "raw_texts": [""],
    }) == ""


def test_structural_pipeline_blocker_is_not_a_quantity_content_rejection():
    from test_recognition_review_acceptance import ten_payload
    payload = ten_payload()
    assert evidence.quantity_content_rejection_only(payload)
    payload["hakodate_canonical_pipeline"]["blockers"].append("hakodate_target_cell_map_missing")
    assert not evidence.quantity_content_rejection_only(payload)


def test_large_ocr_json_uses_registered_compression_without_dropping_values():
    import base64
    import json
    import random
    from fastapi import FastAPI
    from fastapi.middleware.gzip import GZipMiddleware
    from fastapi.testclient import TestClient
    from src.main import app
    configured = next(m for m in app.user_middleware if m.cls is GZipMiddleware)
    transport = FastAPI()
    transport.add_middleware(configured.cls, **configured.kwargs)
    payload = {'raw': ['-', '--', '', '０１'], 'original_evidence': base64.b64encode(
        random.Random(20261022).randbytes(25 * 1024 * 1024)).decode('ascii')}
    @transport.get('/evidence')
    def evidence():
        return payload
    with TestClient(transport) as client:
        response = client.get('/evidence', headers={'Accept-Encoding': 'gzip'})
    assert response.status_code == 200
    assert response.headers['content-encoding'] == 'gzip'
    assert int(response.headers['content-length']) < 32 * 1024 * 1024
    assert len(response.content) > 32 * 1024 * 1024
    assert json.loads(response.content) == payload
