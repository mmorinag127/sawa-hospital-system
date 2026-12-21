from fastapi import APIRouter, Depends, HTTPException, UploadFile, File, Form

from src.api.auth import require_role


router = APIRouter()


def _legacy_ocr_registry_disabled() -> None:
    raise HTTPException(status_code=410, detail="legacy_ocr_registry_disabled")


@router.get("/ocr/facilities", dependencies=[Depends(require_role("admin"))], name="list_facilities")
@router.get("/ocr/templates", dependencies=[Depends(require_role("admin"))])
def list_templates(limit: int = 100):
    _legacy_ocr_registry_disabled()


@router.get("/ocr/templates/{template_id}/image", dependencies=[Depends(require_role("admin"))], name="get_template_image")
@router.delete("/ocr/templates/{template_id}", dependencies=[Depends(require_role("admin"))], name="delete_template")
@router.get("/ocr/templates/{template_id}", dependencies=[Depends(require_role("admin"))])
def get_template(template_id: str):
    _legacy_ocr_registry_disabled()


@router.get(
    "/ocr/templates/{template_id}/debug/{debug_name}",
    dependencies=[Depends(require_role("admin"))],
)
def get_template_debug_image(template_id: str, debug_name: str):
    _legacy_ocr_registry_disabled()


@router.post("/ocr/templates", dependencies=[Depends(require_role("admin"))])
def create_template(body: dict):
    _legacy_ocr_registry_disabled()


@router.post("/ocr/templates/auto", dependencies=[Depends(require_role("admin"))])
async def create_template_auto(
    facility_id: str = Form(...),
    file: UploadFile = File(...),
    template_id: str | None = Form(None),
    facility_prompt: str | None = Form(None),
    rows: int | None = Form(None),
    cols: int | None = Form(None),
    dpi: int | None = Form(None),
):
    _legacy_ocr_registry_disabled()


@router.put("/ocr/templates/{template_id}", dependencies=[Depends(require_role("admin"))])
def update_template(template_id: str, body: dict):
    _legacy_ocr_registry_disabled()


@router.get("/ocr/unclassified", dependencies=[Depends(require_role("admin"))])
def list_unclassified(status: str | None = None, limit: int = 100):
    _legacy_ocr_registry_disabled()


@router.get("/ocr/unclassified/{job_id}", dependencies=[Depends(require_role("admin"))])
def get_unclassified(job_id: str):
    _legacy_ocr_registry_disabled()


@router.post("/ocr/unclassified/{job_id}/resolve", dependencies=[Depends(require_role("admin"))])
def resolve_unclassified(job_id: str, body: dict):
    _legacy_ocr_registry_disabled()


@router.delete("/ocr/facilities/{facility_id}", dependencies=[Depends(require_role("admin"))], name="delete_facility")
@router.get("/ocr/facilities/{facility_id}", dependencies=[Depends(require_role("admin"))])
def get_facility(facility_id: str):
    _legacy_ocr_registry_disabled()


@router.put("/ocr/facilities/{facility_id}", dependencies=[Depends(require_role("admin"))])
def update_facility(facility_id: str, body: dict):
    _legacy_ocr_registry_disabled()
