const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");
const ts = require("typescript");
const exportsObject = {};
vm.runInNewContext(ts.transpileModule(fs.readFileSync(path.join(__dirname, "../src/services/portalProxySession.ts"), "utf8"), {
  compilerOptions: {module: ts.ModuleKind.CommonJS},
}).outputText, { exports: exportsObject, Headers, URL });
const proxy = exportsObject.portalProxyHeaders;
const origin = "https://web-stg-avlnzjjrca-dt.a.run.app";
const token = "ps_" + "a".repeat(43);
const cookies = {"__Host-sawa_session": token, "__Host-sawa_csrf": "csrf"};

test("school injects only GET shared-auth/me; business generation is retained", () => {
  const headers = new Headers({"sec-fetch-site": "same-origin"});
  assert.equal(proxy("/school-lunch/api/backend/shared-auth/me", "GET", headers, cookies, origin).get("authorization"), "Bearer " + token);
  const business = new Headers({origin, "x-sawa-session-generation": "generation"});
  const result = proxy("/school-lunch/api/backend/orders", "POST", business,
    {...cookies, sawa_school_lunch_session_generation: "generation"}, origin);
  assert.equal(result.get("authorization"), null);
  assert.equal(result.get("x-sawa-session-generation"), "generation");
  assert.throws(() => proxy("/school-lunch/api/backend/orders", "POST", business, cookies, origin));
  assert.equal(proxy("/school-lunch/api/backend/shared-auth/me", "POST", new Headers({origin, "x-sawa-csrf": "csrf"}), cookies, origin).get("authorization"), null);
});

test("opaque mutation requires same origin and csrf while machine bearer is unchanged", () => {
  for (const headers of [new Headers(), new Headers({origin}), new Headers({origin: "https://evil.invalid", "x-sawa-csrf": "csrf"})]) {
    assert.throws(() => proxy("/shift/api/backend/runs", "POST", headers, cookies, origin));
  }
  const result = proxy("/shift/api/backend/runs", "POST", new Headers({origin, "x-sawa-csrf": "csrf"}), cookies, origin);
  assert.equal(result.get("authorization"), "Bearer " + token);
  assert.equal(proxy("/api/orders", "POST", new Headers({authorization: "Bearer machine-token"}), cookies, "").get("authorization"), "Bearer machine-token");
});

test("school bootstrap injects once and subsequent checks preserve the cookie generation", () => {
  const bridge = "/school-lunch/api/backend/shared-auth/me";
  const headers = new Headers({"sec-fetch-site": "same-origin"});
  const initial = proxy(bridge, "GET", headers, cookies, origin);
  assert.equal(initial.get("authorization"), "Bearer " + token);
  const established = {...cookies, sawa_school_lunch_auth: token, sawa_school_lunch_session_generation: "school-generation"};
  for (let check = 0; check < 3; check++) {
    assert.equal(proxy(bridge, "GET", headers, established, origin).get("authorization"), null);
  }
  for (const changed of [
    {...established, sawa_school_lunch_auth: "ps_" + "b".repeat(43)},
    {...established, sawa_school_lunch_session_generation: ""},
  ]) {
    assert.equal(proxy(bridge, "GET", headers, changed, origin).get("authorization"), "Bearer " + token);
  }
  assert.throws(() => proxy(bridge, "GET", new Headers({"sec-fetch-site": "cross-site"}), established, origin));
});

test("school bridge never replaces an explicit bearer with another cookie identity", () => {
  const explicit = "Bearer ps_" + "b".repeat(43);
  const result = proxy("/school-lunch/api/backend/shared-auth/me", "GET",
    new Headers({"sec-fetch-site": "same-origin", authorization: explicit}), cookies, origin);
  assert.equal(result.get("authorization"), explicit);
});

test("callback retains Google double-cookie flow and no session is exposed in response", () => {
  assert.equal(proxy("/api/portal/auth/callback", "POST", new Headers({origin: "https://accounts.google.com"}), cookies, origin).get("authorization"), null);
  const source = fs.readFileSync(path.join(__dirname, "../src/proxy.ts"), "utf8");
  assert.match(source, /NextResponse\.next\(\{ request: \{ headers \} \}\)/);
  assert.doesNotMatch(source, /NextResponse\.(?:next|rewrite)\([^\n]*\{ headers \}\)/);
});

test("release verification host rejects mutations without blocking promoted production", () => {
  const exported = {};
  const environment = {SAWA_RELEASE_READ_ONLY: "1"};
  const next = {
    json: (body, options) => ({body, ...options, headers: new Headers(options?.headers)}),
    next: () => ({status: 200, headers: new Headers()}),
  };
  vm.runInNewContext(ts.transpileModule(fs.readFileSync(path.join(__dirname, "../src/proxy.ts"), "utf8"), {
    compilerOptions: {module: ts.ModuleKind.CommonJS},
  }).outputText, {exports: exported, process: {env: environment}, Headers, URL,
    require: name => name === "next/server" ? {NextResponse: next} : name.endsWith("requestId") ? {requestId: () => "req-test"} : {portalProxyHeaders: () => new Headers()}});
  const request = (host, method) => ({headers: new Headers({host}), method,
    nextUrl: {pathname: "/api/orders"}, cookies: {getAll: () => []}});
  for (const method of ["POST", "PUT", "PATCH", "DELETE"]) {
    assert.equal(exported.proxy(request("verify-123---web-prod.a.run.app", method)).status, 503);
    assert.equal(exported.proxy(request("web-prod-avlnzjjrca-dt.a.run.app", method)).status, 200);
  }
  assert.equal(exported.proxy(request("verify-123---web-prod.a.run.app", "GET")).status, 200);
  delete environment.SAWA_RELEASE_READ_ONLY;
  assert.equal(exported.proxy(request("web-stg.a.run.app", "POST")).status, 200);
});
