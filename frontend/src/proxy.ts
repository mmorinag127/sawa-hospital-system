import { requestId } from "./services/requestId";
import { NextResponse } from "next/server";
import type { NextRequest } from "next/server";
import { portalProxyHeaders } from "./services/portalProxySession";

// Canonicalize to the stable `a.run.app` domain (matches existing OAuth allowed origins).
const CANONICAL_HOST = "web-prod-avlnzjjrca-dt.a.run.app";
const ALT_HOSTS = new Set(["web-prod-167795504375.asia-northeast2.run.app"]);

export function proxy(request: NextRequest) {
  const identifier = requestId(request.headers.get("x-request-id"));
  const respond = (response: NextResponse) => { response.headers.set("X-Request-Id", identifier); return response; };
  const host = (request.headers.get("host") || "").split(":")[0];
  if (ALT_HOSTS.has(host)) {
    const url = request.nextUrl.clone();
    url.protocol = "https:";
    url.host = CANONICAL_HOST;
    // Cloud Run may forward the internal container port (8080) in nextUrl.
    // Ensure we don't leak that port into public redirects.
    url.port = "";
    return respond(NextResponse.redirect(url, 308));
  }
  if (process.env.SAWA_RELEASE_READ_ONLY === "1" && host !== CANONICAL_HOST &&
      !request.nextUrl.pathname.startsWith("/api/portal/") && !request.nextUrl.pathname.startsWith("/api/hospital/portal/") && !["GET", "HEAD", "OPTIONS"].includes(request.method)) {
    return NextResponse.json({ error: "release_maintenance" }, {
      status: 503, headers: { "X-Request-Id": identifier, "Retry-After": "300", "Cache-Control": "no-store" },
    });
  }
  const pathname = request.nextUrl.pathname;
  let headers: Headers;
  try {
    headers = portalProxyHeaders(pathname, request.method, request.headers,
      Object.fromEntries(request.cookies.getAll().map(cookie => [cookie.name, cookie.value])),
      process.env.PORTAL_PUBLIC_ORIGIN || "");
  } catch {
    return NextResponse.json({ error: "portal_session_request_rejected" }, { status: 403, headers: { "X-Request-Id": identifier } });
  }
  const hospitalRoots = new Set([
    "orders", "weekly-orders", "pdf-upload", "daily-delivery-notes", "totals",
    "facilities", "facility-master", "facility-orders", "menus", "base-menus",
    "menu-masters", "menu-rules", "shipping", "shipping-history", "order-forms",
    "weekly-weight-output", "ocr-facilities", "ocr-queue", "ocr-results",
    "ocr-templates", "ocr-training-data", "system-process-logs", "system-status",
    "manual-library",
  ]);
  const root = pathname.split("/")[1] || "";
  if (hospitalRoots.has(root)) {
    const url = request.nextUrl.clone();
    url.pathname = `/hospital${pathname}`;
    return respond(NextResponse.redirect(url, 308));
  }
  headers.set("X-Request-Id", identifier);
  return respond(NextResponse.next({ request: { headers } }));
}

export const config = {
  matcher: "/:path*",
};
