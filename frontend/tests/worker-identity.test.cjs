const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");
const ts = require("typescript");
const worker = "https://worker-stg-avlnzjjrca-dt.a.run.app";

function load(file, extra = {}) {
  const exports = {};
  const source = fs.readFileSync(path.join(__dirname, "../src", file + ".ts"), "utf8");
  const code = ts.transpileModule(source, {compilerOptions: {module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022}}).outputText;
  vm.runInNewContext(code, {exports, URL, Headers, AbortSignal, ...extra});
  return exports;
}

test("metadata request uses only the fixed service origin and a separate identity header", async () => {
  let calls = 0;
  const {workerIdentity} = load("services/workerIdentity", {fetch: async (url, init) => {
    calls++;
    assert.equal(url.hostname, "metadata.google.internal");
    assert.equal(url.searchParams.get("audience"), worker);
    assert.equal(init.redirect, "error");
    assert.equal(init.headers["Metadata-Flavor"], "Google");
    return new Response("fake.identity.token", {headers: {"Metadata-Flavor": "Google"}});
  }});
  for (const bad of [worker + "/orders", worker + ".example", "http://localhost"]) {
    await assert.rejects(workerIdentity(bad), /invalid_worker_audience/);
  }
  const result = await workerIdentity(worker);
  assert.deepEqual({...result}, {"x-serverless-authorization": "Bearer fake.identity.token"});
  assert.equal(calls, 1);
});

test("missing metadata, bad tokens and redirects cannot fall back to anonymous traffic", async () => {
  for (const response of [new Response("a.b.c"), new Response("bad", {headers: {"Metadata-Flavor": "Google"}}), new Response(null, {status: 302})]) {
    const {workerIdentity} = load("services/workerIdentity", {fetch: async () => response});
    await assert.rejects(workerIdentity(worker));
  }
});

test("user bearer and cookie survive removal of client service credentials", () => {
  const {portalProxyHeaders} = load("services/portalProxySession");
  const result = portalProxyHeaders("/api/orders", "GET", new Headers({
    authorization: "Bearer user", cookie: "session=demo", "X-Serverless-Authorization": "Bearer supplied",
  }), {}, "");
  assert.equal(result.get("authorization"), "Bearer user");
  assert.equal(result.get("cookie"), "session=demo");
  assert.equal(result.has("x-serverless-authorization"), false);
});

test("IAM routes use the handler for both API prefixes, preserving the dedicated portal only", async () => {
  const env = {SAWA_WORKER_IAM:"1", API_PROXY_TARGET:worker, SHIFT_WEB_PROXY_TARGET:"https://shift.example",
    PORTAL_AUTH_PROXY_TARGET:"https://portal.example", SCHOOL_LUNCH_WEB_PROXY_TARGET:"https://school.example"};
  const config = {};
  vm.runInNewContext(fs.readFileSync(path.join(__dirname,"../next.config.js"), "utf8"), {module:config, process:{env}, __dirname});
  const routes = (await config.exports.rewrites()).beforeFiles;
  assert.ok(!routes.some(r => r.destination.startsWith(worker)));
  assert.ok(routes.some(r => r.destination.startsWith("https://portal.example")));
  for (const prefix of ["https://school.example", "https://shift.example"]) {
    assert.ok(!routes.some(r => r.destination.startsWith(prefix)));
  }
});

test("both hospital prefixes forward the original query and no service token reaches the browser", async () => {
  const {EventEmitter} = require("node:events");
  const {Readable} = require("node:stream");
  const seen = [];
  const axios = {default:{request: async options => {
    seen.push(options);
    return {status:200, headers:{"x-serverless-authorization":"Bearer private"},data:Readable.from([])};
  }}};
  const session = load("services/portalProxySession");
  let unavailable = false;
  const identity = {workerIdentity: async audience => {
    assert.equal(audience, worker);
    if (unavailable) throw Error("metadata");
    return {"x-serverless-authorization":"Bearer private"};
  }};
  const {default:handler} = load("pages/api/[...path]", {
    AbortController, process:{env:{API_PROXY_TARGET:worker, SAWA_WORKER_IAM:"1"}},
    require: name => name === "axios" ? axios : name.endsWith("workerIdentity") ? identity :
      name.endsWith("portalProxySession") ? session : name.endsWith("requestId") ? {requestId:()=>"request"} : require(name),
  });
  async function send(prefix, encoding) {
    const req = Object.assign(new EventEmitter(), {url:prefix+"/orders/a%20b?x=a?b&x=2", method:"HEAD", cookies:{},
      headers:{...(encoding ? {"accept-encoding":encoding} : {}),authorization:"Bearer operator", "x-serverless-authorization":"unexpected"}});
    const res = Object.assign(new EventEmitter(), {headers:{}, setHeader(k,v){this.headers[k]=v;},
      status(code){this.code=code;return this;},json(body){this.body=body;},end(){}});
    await handler(req,res);
    return res;
  }
  for (const prefix of ["/api", "/api/hospital"]) {
    const res = await send(prefix);
    assert.equal(res.code,200);
    assert.equal(res.headers["x-serverless-authorization"],undefined);
    const call = seen.at(-1);
    assert.equal(call.url,worker+"/orders/a%20b?x=a?b&x=2");
    assert.equal(call.headers.authorization,"Bearer operator");
    assert.equal(call.headers["x-serverless-authorization"],"Bearer private");
    assert.equal(call.headers["accept-encoding"],"identity");
    assert.equal(call.maxRedirects,0);
    await send(prefix,"gzip, br");
    assert.equal(seen.at(-1).headers["accept-encoding"],"gzip, br");
  }
  unavailable = true;
  assert.equal((await send("/api/hospital")).code,503);
  assert.equal(seen.length,4);
});

test("private assistant identity stays within the configured worker environment", async () => {
  const target = worker.replace("worker-", "agent-");
  const calls = [];
  const {agentIdentity} = load("services/workerIdentity", {fetch: async url => {
    calls.push(url.searchParams.get("audience"));
    return new Response("a.b.c", {headers: {"Metadata-Flavor": "Google"}});
  }});
  for (const bad of [worker, target + "/other", target.replace("-stg", "-prod"), target + ".invalid"]) {
    await assert.rejects(agentIdentity(bad, worker), /invalid_agent_audience/);
  }
  const headers = await agentIdentity(target, worker);
  assert.equal(headers["x-serverless-authorization"], "Bearer a.b.c");
  assert.deepEqual(calls, [target]);
});
