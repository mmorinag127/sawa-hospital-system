"""Per-browser staging selection. Production is never a selectable target."""
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict

from src.api.auth import require_role
from src.api.staging_copy_oidc import authorize_refresh
from src import db, staging_data as datasets

router = APIRouter()
operator = [Depends(require_role("operator"))]
refresh_operator = [Depends(authorize_refresh)]


class Selection(BaseModel):
    model_config = ConfigDict(extra="forbid")
    dataset: str


@router.get("/system/staging-dataset-ready", dependencies=operator)
def ready(response: Response):
    if not datasets.staging_runtime():
        raise HTTPException(404, "Not found")
    with db.get_engine().connect() as connection:
        from sqlalchemy import text
        connection.execute(text("SELECT 1"))
    if datasets.current_dataset() != "test":
        from src.services.canonical_facility_store import read_snapshot
        read_snapshot()
    response.headers["Cache-Control"] = "no-store"
    return {"dataset": datasets.current_dataset(), "ready": True}


@router.get("/staging-datasets", dependencies=operator)
def choices(request: Request, response: Response, include_refresh: bool = False):
    response.headers["Cache-Control"] = "no-store"
    if not datasets.staging_runtime():
        return {"enabled": False}
    refresh_info = {}
    if include_refresh:
        try:
            refresh_info["refresh"] = refresh_status(response)
        except HTTPException as exc:
            if exc.status_code != 503:
                raise
            refresh_info.update(refresh=None, refresh_error="コピー更新の状態を取得できません。")
    selected = request.cookies.get(datasets.COOKIE, "test")
    options = [{"id": "test", "label": "テスト用", "available": True}]
    try:
        options.extend(datasets.snapshot_choices())
        error = None if selected in {item["id"] for item in options} else "選択したコピーは利用できません。テスト用を選び直してください。"
    except datasets.DatasetUnavailable:
        options.append({"id": "unavailable", "label": "本番再現用（準備未完了）", "available": False})
        error = None if selected == "test" else "本番コピーを確認できません。テスト用へ戻すか管理者に確認してください。"
    return {"enabled": True, "selected": selected, "options": options, "error": error, **refresh_info}


@router.put("/staging-datasets", dependencies=operator)
def select_dataset(body: Selection, response: Response, request: Request):
    if not datasets.staging_runtime():
        raise HTTPException(404, "Not found")
    try:
        with datasets.dataset_context(body.dataset):
            with db.get_engine().connect() as connection:
                from sqlalchemy import text
                connection.execute(text("SELECT 1"))
        from src.services.staging_copy_retention import select
        select(request, response, body.dataset)
    except datasets.DatasetUnavailable as exc:
        raise HTTPException(409, str(exc)) from exc
    response.set_cookie(datasets.COOKIE, body.dataset, path="/", secure=True,
                        httponly=True, samesite="strict")
    response.headers["Cache-Control"] = "no-store"
    return {"selected": body.dataset}


@router.post("/staging-datasets/renew", dependencies=operator)
def renew_selection(body: Selection, request: Request):
    from src.services import staging_copy_retention as retention
    if not datasets.staging_runtime():
        raise HTTPException(404, "Not found")
    token = request.cookies.get(retention.PIN_COOKIE)
    if not token or not retention.AUTO.fullmatch(body.dataset) or request.cookies.get(datasets.COOKIE) != body.dataset:
        raise HTTPException(409, "copy_selection_changed")
    try:
        retention.update_selection(body.dataset, token, token)
    except datasets.DatasetUnavailable as exc:
        raise HTTPException(409, str(exc)) from exc
    return {"selected": body.dataset}


class RefreshRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    request_id: str


@router.get("/staging-datasets/refresh", dependencies=refresh_operator)
def refresh_status(response: Response):
    if not datasets.staging_runtime():
        raise HTTPException(404, "Not found")
    from src.services import staging_copy_refresh_service as refresh
    response.headers["Cache-Control"] = "no-store"
    try:
        return refresh.status()
    except (refresh.RefreshError, datasets.DatasetUnavailable) as exc:
        raise HTTPException(503, str(exc)) from None


@router.post("/staging-datasets/refresh", status_code=202, dependencies=refresh_operator)
def start_refresh(body: RefreshRequest, response: Response, request: Request):
    if not datasets.staging_runtime():
        raise HTTPException(404, "Not found")
    from src.services import staging_copy_refresh_service as refresh
    response.headers["Cache-Control"] = "no-store"
    try:
        return refresh.request_refresh(body.request_id, scheduled=getattr(request.state, "scheduled_copy", False))
    except (refresh.RefreshError, datasets.DatasetUnavailable) as exc:
        raise HTTPException(409, str(exc)) from None
