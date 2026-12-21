"""Preserve validation, operation IDs and authenticated 410s for retired clients."""
from fastapi import APIRouter, Depends, HTTPException, Query, Request, status

from src.api.auth import require_role


def _gone(request: Request) -> None:
    path = request.scope["route"].path_format
    endpoint = path.split("/{order_id}/", 1)[1].split("/{", 1)[0]
    raise HTTPException(
        status_code=410,
        detail={
            "error": "legacy_order_workflow_disabled",
            "endpoint": endpoint,
            "message": "注文処理は workflow-v2 に移行しました。この旧 order workflow endpoint は使用できません。",
            "replacement": "workflow-v2",
        },
    )


def _gone_order(request: Request, order_id: str):
    _gone(request)


def _gone_draft_query(request: Request, order_id: str, compact: bool = Query(default=False), quantity_assignment_strategy: str | None = Query(default=None), sheet_mode: str | None = Query(default=None)):
    _gone(request)


def _gone_refresh_query(request: Request, order_id: str, refresh: bool = Query(default=True)):
    _gone(request)


def _gone_decision(request: Request, order_id: str, decision_type: str, body: dict | None = None):
    _gone(request)


def _gone_page_query(request: Request, order_id: str, preview_only: bool = Query(default=False), quantity_assignment_strategy: str | None = Query(default=None)):
    _gone(request)


def _gone_with_body(request: Request, order_id: str, body: dict):
    _gone(request)


def _gone_optional_body(request: Request, order_id: str, body: dict | None = None):
    _gone(request)


def register_retired_order_routes(router: APIRouter) -> None:
    for method, path, handler, name, code in (
        ("POST", "/{order_id}/bags/rebuild", _gone_order, "rebuild_bag_summary", None),
        ("GET", "/{order_id}/draft-sheet", _gone_draft_query, "get_draft_sheet", None),
        ("GET", "/{order_id}/workflow-state", _gone_refresh_query, "get_order_workflow_state", None),
        ("GET", "/{order_id}/critical-decisions", _gone_order, "get_order_critical_decisions", None),
        ("POST", "/{order_id}/critical-decisions/{decision_type}", _gone_decision, "choose_order_critical_decision", None),
        ("GET", "/{order_id}/ocr-pages", _gone_page_query, "get_ocr_pages", None),
        ("GET", "/{order_id}/ocr-sheet", _gone_order, "get_ocr_sheet", None),
        ("POST", "/{order_id}/hakodate-template-candidate/approve", _gone_order, "approve_hakodate_template_candidate", None),
        ("POST", "/{order_id}/ocr-apply", _gone_with_body, "apply_ocr_markdown", None),
        ("POST", "/{order_id}/ocr-sheet-save", _gone_with_body, "save_ocr_sheet", None),
        ("POST", "/{order_id}/draft-sheet", _gone_with_body, "save_draft_sheet", None),
        ("POST", "/{order_id}/draft-sheet/switch-evidence", _gone_order, "switch_draft_sheet_evidence", None),
        ("POST", "/{order_id}/draft-sheet/keep-current", _gone_order, "keep_current_draft_sheet", None),
        ("GET", "/{order_id}/draft-sheet/candidate-preview", _gone_order, "get_candidate_draft_sheet_preview", None),
        ("POST", "/{order_id}/draft-sheet/force-weekly-menu", _gone_optional_body, "force_draft_sheet_weekly_menu", None),
        ("POST", "/{order_id}/draft-sheet/force-facility-schema", _gone_optional_body, "force_draft_sheet_facility_schema", None),
        ("POST", "/{order_id}/draft-sheet/apply-patch-candidate", _gone_optional_body, "apply_patch_candidate", None),
        ("POST", "/{order_id}/ocr-review", _gone_optional_body, "review_ocr_sheet", None),
        ("POST", "/{order_id}/facility", _gone_with_body, "set_facility", status.HTTP_200_OK),
        ("POST", "/{order_id}/week", _gone_with_body, "set_week", status.HTTP_200_OK),
        ("PUT", "/{order_id}/facility-template-columns", _gone_with_body, "save_facility_template_columns", None),
        ("PUT", "/{order_id}/lines", _gone_with_body, "update_lines", None),
        ("POST", "/{order_id}/confirm", _gone_optional_body, "confirm_order", status.HTTP_202_ACCEPTED),
        ("POST", "/{order_id}/reparse", _gone_order, "reparse_order", status.HTTP_202_ACCEPTED),
        ("POST", "/{order_id}/ocr-rerun", _gone_order, "rerun_ocr_pipeline", status.HTTP_202_ACCEPTED),
        ("POST", "/{order_id}/ocr-recover", _gone_order, "recover_ocr", status.HTTP_202_ACCEPTED),
    ):
        router.add_api_route(path, handler, methods=[method], name=name, status_code=code,
                             dependencies=[Depends(require_role("operator"))])


router = APIRouter()
register_retired_order_routes(router)
