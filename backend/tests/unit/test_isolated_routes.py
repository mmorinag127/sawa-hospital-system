"""Exercise the installed routes with synthetic requests, including denial."""
from types import SimpleNamespace
import re

from fastapi import FastAPI
from fastapi.testclient import TestClient
from src.api import retired_order_routes, retired_ocr_routes


def test_retired_routes_keep_role_and_gone_response(monkeypatch):
    monkeypatch.setenv("AUTH_DISABLED", "false")
    for router, prefix, role, expected in (
        (retired_order_routes.router, "/orders", "operator", 26),
        (retired_ocr_routes.router, "", "admin", 15),
    ):
        app = FastAPI()
        app.include_router(router, prefix=prefix)
        assert len(router.routes) == expected
        client = TestClient(app)
        for route in router.routes:
            # Other auth tests reload the module. Override the dependency actually
            # bound by FastAPI at route registration, and verify the required role.
            guard, = route.dependant.dependencies
            user, = guard.dependencies
            dependency = user.call
            assert dependency.__module__ == "src.api.auth"
            assert dependency.__name__ == f"get_current_{role}"
            url = prefix + re.sub(r"{[^}]+}", "sample", route.path)
            body = {}
            if url.endswith("/templates/auto"):
                body = {"files": {"file": ("test.txt", b"sample")}, "data": {"facility_id": "sample"}}
            elif route.body_field:
                body = {"json": {}}
            method, = route.methods
            app.dependency_overrides[dependency] = lambda: SimpleNamespace(role="denied")
            assert client.request(method, url, **body).status_code == 403, url
            app.dependency_overrides[dependency] = lambda: SimpleNamespace(role=role)
            response = client.request(method, url, **body)
            assert response.status_code == 410, (url, response.text)
            if route.body_field and route.body_field.field_info.is_required():
                assert client.request(method, url).status_code == 422, url
        client.close()
