"""HTTP protections shared by the authentication and business applications."""
import os

from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from starlette.responses import JSONResponse

from src.lib.request_observability import RequestObservabilityMiddleware
from src.lib.rate_limit import rate_limit_response


def configure_http_middleware(app, portal_only: bool = False):
    if not portal_only:
        from src.staging_data import DatasetMiddleware
        app.add_middleware(DatasetMiddleware)
    app.add_middleware(GZipMiddleware, minimum_size=1000, compresslevel=1)

    @app.middleware("http")
    async def block_canonical_writes_during_get(request, call_next):
        if not portal_only and request.url.path != "/health" and not request.url.path.startswith("/portal/") and os.environ.get("SAWA_RELEASE_READ_ONLY") == "1" and request.method not in {"GET", "HEAD", "OPTIONS"}:
            return JSONResponse({"detail": "release_maintenance"}, status_code=503,
                                headers={"Retry-After": "300", "Cache-Control": "no-store"})
        if portal_only or str(request.method or "").upper() != "GET":
            return await call_next(request)
        from src.services.read_only_request_guard_service import read_only_request_guard
        with read_only_request_guard(method=request.method, path=str(request.url.path)):
            return await call_next(request)

    origins = [item.strip() for item in os.getenv("CORS_ALLOW_ORIGINS", "").split(",") if item.strip()]
    if origins:
        app.add_middleware(CORSMiddleware, allow_origins=origins, allow_credentials=True,
                           allow_methods=["*"], allow_headers=["*"])

    @app.middleware("http")
    async def security(request, call_next):
        response = rate_limit_response(request)
        if response is None:
            response = await call_next(request)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
        response.headers.setdefault("Referrer-Policy", "no-referrer")
        framed = response.headers.get("content-type", "").startswith(("application/pdf", "text/html"))
        response.headers.setdefault("X-Frame-Options", "SAMEORIGIN" if framed else "DENY")
        response.headers.setdefault("Content-Security-Policy", "frame-ancestors 'self'" if framed else "frame-ancestors 'none'")
        return response

    app.add_middleware(RequestObservabilityMiddleware)
