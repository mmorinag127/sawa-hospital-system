"""Independent portal authentication runtime."""
from fastapi import FastAPI
from src.api import health, portal
from src.http_middleware import configure_http_middleware

app = FastAPI(title="Sawa Portal Auth Service", openapi_url=None, docs_url=None, redoc_url=None)
# Only the liveness endpoint belongs to this service, not business backlog metrics.
app.include_router(health.router, include_in_schema=False)
app.router.routes[:] = [route for route in app.router.routes if route.path == "/health"]
app.include_router(portal.router)
configure_http_middleware(app, portal_only=True)
