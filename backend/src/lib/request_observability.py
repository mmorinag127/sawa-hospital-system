"""Request-scoped identifiers and credential-free structured access events."""
from contextvars import ContextVar
import json
import os
import re
import time
import uuid

request_id: ContextVar[str] = ContextVar("request_id", default="")

def extract_request_id(value):
    return value if value and re.fullmatch(r"[A-Za-z0-9._-]{1,128}", value) else uuid.uuid4().hex

def outgoing_request_id_headers():
    return {"X-Request-Id": request_id.get()} if request_id.get() else {}

class RequestObservabilityMiddleware:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        headers = dict(scope.get("headers", []))
        identifier = extract_request_id(headers.get(b"x-request-id", b"").decode("latin1"))
        token = request_id.set(identifier)
        started, status = time.monotonic(), 500
        async def tracked_send(message):
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
                message["headers"] = [(k, v) for k, v in message.get("headers", []) if k.lower() != b"x-request-id"] + [(b"x-request-id", identifier.encode())]
            await send(message)
        try:
            await self.app(scope, receive, tracked_send)
        finally:
            if os.getenv("K_SERVICE") or os.getenv("LOG_FORMAT", "").lower() == "json":
                event = dict(severity="ERROR" if status >= 500 else "WARNING" if status >= 400 else "INFO", message="HTTP request", request_id=identifier, service=os.getenv("K_SERVICE", "backend"), method=scope["method"], path=scope["path"], status_code=status, duration_ms=round((time.monotonic()-started)*1000, 2))
                trace = headers.get(b"x-cloud-trace-context", b"").decode("latin1").split("/")[0]
                if re.fullmatch(r"[a-fA-F0-9]{32}", trace):
                    event["logging.googleapis.com/trace"] = f"projects/{os.getenv('GOOGLE_CLOUD_PROJECT', os.getenv('PROJECT_ID', ''))}/traces/{trace}"
                print(json.dumps(event), flush=True)
            request_id.reset(token)
