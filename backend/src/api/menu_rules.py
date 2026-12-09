from fastapi import APIRouter, Depends, Header, HTTPException

from src.api.auth import UserContext, require_role
from src.api.menu_rule_schemas import MenuRuleDeleteResponse, MenuRuleListResponse, MenuRuleSaveResponse, MenuRuleUpdateResponse
from src.services import menu_edit_revision_service, menu_rule_service

router = APIRouter()


@router.get("", dependencies=[Depends(require_role("operator"))], response_model=None, responses={200: {"model": MenuRuleListResponse}})
def list_menu_rules(rule_type: str | None = None):
    return menu_rule_service.list_rules(rule_type)


@router.post("", response_model=None, responses={200: {"model": MenuRuleSaveResponse}})
def create_menu_rule(body: dict, if_match: str | None = Header(default=None, alias="If-Match"), user: UserContext = Depends(require_role("operator"))):
    try:
        rule = menu_rule_service.create_rule(body, if_match, user.account)
    except menu_edit_revision_service.RevisionPreconditionRequired as exc:
        raise HTTPException(status_code=428, detail=str(exc)) from exc
    except menu_edit_revision_service.RevisionConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return rule


@router.put("/{rule_id}", response_model=None, responses={200: {"model": MenuRuleUpdateResponse}})
def update_menu_rule(rule_id: str, body: dict, if_match: str | None = Header(default=None, alias="If-Match"), user: UserContext = Depends(require_role("operator"))):
    try:
        updated = menu_rule_service.update_rule(rule_id, body, if_match, user.account)
    except menu_edit_revision_service.RevisionPreconditionRequired as exc:
        raise HTTPException(status_code=428, detail=str(exc)) from exc
    except menu_edit_revision_service.RevisionConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    if updated is None:
        raise HTTPException(status_code=404, detail="not found")
    return {"updated": True, **updated}


@router.delete("/{rule_id}", response_model=None, responses={200: {"model": MenuRuleDeleteResponse}})
def delete_menu_rule(rule_id: str, if_match: str | None = Header(default=None, alias="If-Match"), user: UserContext = Depends(require_role("operator"))):
    try:
        deleted = menu_rule_service.delete_rule(rule_id, if_match, user.account)
    except menu_edit_revision_service.RevisionPreconditionRequired as exc:
        raise HTTPException(status_code=428, detail=str(exc)) from exc
    except menu_edit_revision_service.RevisionConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    if not deleted:
        raise HTTPException(status_code=404, detail="not found")
    return deleted
