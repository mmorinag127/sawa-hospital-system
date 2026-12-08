"""Per-instance, thread-safe sliding windows. Shared limits require a shared store."""
from collections import deque
import math
import os
import re
from threading import Lock
import time
from starlette.responses import JSONResponse

class SlidingWindowLimiter:
    def __init__(self):
        self.windows = {}
        self.lock = Lock()

    def retry_after(self, key, maximum, window, now=None):
        now = time.monotonic() if now is None else now
        with self.lock:
            for old_key, (entries, expiry) in list(self.windows.items()):
                if not entries or entries[-1] + expiry <= now:
                    del self.windows[old_key]
            entries, _ = self.windows.setdefault(key, (deque(), window))
            while entries and entries[0] <= now - window:
                entries.popleft()
            if len(entries) >= maximum:
                return max(1, math.ceil(entries[0] + window - now))
            entries.append(now)
            return 0

limiter = SlidingWindowLimiter()

def rate_limit_response(request):
    if os.getenv("RATE_LIMIT_ENABLED", "true").lower() == "false":
        return None
    path = request.url.path
    if path in {"/portal/auth/start", "/portal/auth/callback", "/portal/automation/auth"}:
        scope, prefix, maximum = "portal", "PORTAL_AUTH", 20
    elif path in {"/ingest/upload", "/ingest/upload-preview", "/ingest/retry"} or re.fullmatch(r"/ingest/uploads/[^/]+/(start|retry)", path):
        scope, prefix, maximum = "ocr", "OCR", 30
    else:
        return None
    maximum = max(1, int(os.getenv(prefix + "_RATE_LIMIT_MAX", str(maximum))))
    window = max(1, int(os.getenv(prefix + "_RATE_LIMIT_WINDOW_SECONDS", "60")))
    ip = request.headers.get("x-forwarded-for", "").split(",")[0].strip() or (request.client.host if request.client else "unknown")
    retry = limiter.retry_after((scope, ip), maximum, window)
    if retry:
        return JSONResponse({"detail": "Too many requests"}, status_code=429, headers={"Retry-After": str(retry), "Cache-Control": "no-store"})
    return None
