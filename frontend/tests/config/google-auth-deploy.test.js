const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const yaml = require("js-yaml");
const os = require("node:os");
const {spawnSync} = require("node:child_process");

const repoRoot = path.resolve(__dirname, "../../..");
const read = (relativePath) => fs.readFileSync(path.join(repoRoot, relativePath), "utf8");

test('predeploy reads one bounded status body and preserves strict quality refusal', () => {
  for (const [strict, gate, success] of [['0', 'fail', true], ['1', 'pass', true], ['1', 'fail', false]]) {
    const directory = fs.mkdtempSync(path.join(os.tmpdir(), 'predeploy-demand-'));
    try {
      const calls = path.join(directory, 'calls');
      fs.writeFileSync(path.join(directory, 'curl'), `#!/bin/bash
url="\${!#}"
printf '%s\\n' "$url" >> "$TEST_CALLS"
[[ " $* " == *" --connect-timeout 10 "* && " $* " == *" --max-time 60 "* ]] || exit 91
if [[ "$*" == *"-o /dev/null"* ]]; then
  if [[ "$url" == *'/orders?'* && "$*" != *'Authorization:'* ]]; then printf 401; else printf 200; fi
else
  printf '%s' "$TEST_STATUS"
fi
`, { mode: 0o700 });
      const status = { intake: { mode: 'manual_upload', manual_upload_enabled: true, manual_upload_storage: { configured: true } },
        oauth_config: { configured: true }, ocr_reparse_quality: { gate: { status: gate } } };
      const result = spawnSync('bash', ['scripts/predeploy_env_checks.sh'], { cwd: repoRoot, encoding: 'utf8', env: {
        ...process.env, PATH: directory + path.delimiter + process.env.PATH,
        WEB_URL: 'https://web.invalid', WORKER_URL: 'https://worker.invalid', AUTHORIZATION_HEADER: 'Bearer authored-test',
        CHECK_WEB_PROXY: '1', STRICT_OCR_QUALITY: strict, TEST_STATUS: JSON.stringify(status), TEST_CALLS: calls,
      } });
      assert.equal(result.status === 0, success, result.stdout + result.stderr);
      const urls = fs.readFileSync(calls, 'utf8').trim().split('\n');
      assert.deepEqual(urls.filter(url => url.startsWith('https://worker.invalid/system/status')),
        [`https://worker.invalid/system/status?view=${strict === '1' ? 'quality' : 'configuration'}`]);
      for (const url of urls.filter(url => url.includes('/orders?') && !url.endsWith('include_ocr=false'))) {
        assert.equal(new URL(url).searchParams.get('limit'), '1');
      }
      assert.ok(urls.includes('https://web.invalid/api/system/status?view=configuration'));
      assert.ok(!urls.some(url => url.includes('view=full')));
    } finally { fs.rmSync(directory, { recursive: true, force: true }); }
  }
});

test('agent base resolution uses registry bytes under existing deploy permissions', () => {
  const job = yaml.load(read('.github/workflows/deploy-stg.yml')).jobs['build-agent'];
  const step = job.steps.find(step => step.id === 'inputs');
  const image = job.steps.find(step => step.id === 'image');
  assert.equal(image.env, undefined);
  assert.ok(image.run.includes('base_image="${{ steps.inputs.outputs.base_image }}"'));
  assert.ok(step.run.includes('echo "base_image=$base_image" >> "$GITHUB_OUTPUT"'));
  assert.ok(step.run.includes('backend/scripts/backend_base_fingerprint.py backend'));
  assert.ok(step.run.includes('scripts/resolve_backend_base_image.py --fingerprint "$fingerprint"'));
  assert.doesNotMatch(step.run, /BUILT_BACKEND_IMAGE|BACKEND_CHANGED|run services describe worker-stg/);
  const script = step.run.slice(step.run.indexOf('fingerprint="$('), step.run.indexOf('export VERIFIED_BASE')) + '\nprintf "%s" "$base_image"\n';
  const prefix = 'asia-northeast2-docker.pkg.dev/sawahospitalsystem/backend/';
  const digest = prefix + 'backend@sha256:' + 'a'.repeat(64);
  for (const [resolved, resolverStatus, success] of [
    [digest, 0, true],
    ['', 0, false],
    [digest, 1, false],
    [prefix+'frontend@sha256:'+'a'.repeat(64), 0, false],
  ]) {
    const directory = fs.mkdtempSync(path.join(os.tmpdir(), 'agent-registry-contract-'));
    try {
      fs.writeFileSync(path.join(directory, 'gcloud'), '#!/bin/bash\ncase "$*" in\n"auth configure-docker "*) exit 0;;\n"artifacts docker images describe "*) exit 1;;\n*) exit 91;;\nesac\n', {mode:0o700});
      fs.writeFileSync(path.join(directory, 'python3'), '#!/bin/bash\ncase "$*" in\n"backend/scripts/backend_base_fingerprint.py backend") printf "%s\\n" "$TEST_FINGERPRINT";;\n"scripts/resolve_backend_base_image.py --fingerprint $TEST_FINGERPRINT") printf "%s\\n" "$TEST_RESOLVED_IMAGE"; exit "$TEST_RESOLVER_STATUS";;\n*) exit 92;;\nesac\n', {mode:0o700});
      const result = spawnSync('bash', ['-euc', script], {encoding:'utf8', env:{...process.env,
        PATH:directory+path.delimiter+process.env.PATH, GITHUB_REF:'refs/heads/develop',
        GITHUB_REPOSITORY:'mmorinag127/sawa-hospital-system', PROJECT_ID:'sawahospitalsystem',
        REGION:'asia-northeast2', GITHUB_SHA:'b'.repeat(40), TEST_FINGERPRINT:'c'.repeat(64),
        TEST_RESOLVER_STATUS:String(resolverStatus), TEST_RESOLVED_IMAGE:resolved}});
      assert.equal(result.status === 0, success, JSON.stringify({resolved,resolverStatus,stderr:result.stderr}));
      if (success) assert.equal(result.stdout, digest);
    } finally {fs.rmSync(directory, {recursive:true, force:true});}
  }
});

function oidcSteps(workflow) {
  return Object.entries(workflow.jobs).flatMap(([jobName, job]) =>
    (job.steps || []).filter(step => step.uses === "google-github-actions/auth@v3" && step.with?.token_format === "id_token")
      .map(step => ({ jobName, ...step })));
}

function assertOidcContract(workflow, expected) {
  const actual = oidcSteps(yaml.load(workflow));
  assert.deepEqual(actual.map(step => `${step.jobName}:${step.id}`).sort(), expected.map(step => `${step.jobName}:${step.id}`).sort());
  for (const step of actual) {
    const contract = expected.find(item => item.jobName === step.jobName && item.id === step.id);
    assert.equal(step.with.token_format, "id_token");
    assert.equal(step.with.id_token_audience, contract.audience ?? "${{ env.GOOGLE_OAUTH_CLIENT_ID }}");
    assert.equal(step.with.id_token_include_email, contract.healthOnly ? undefined : true);
    assert.equal(step.with.workload_identity_provider, contract.provider);
    assert.equal(step.with.service_account, contract.serviceAccount);
  }
}

test("staging deploy requires a dedicated Google OAuth client", () => {
  const workflow = read(".github/workflows/deploy-stg.yml");

  assert.match(workflow, /GOOGLE_OAUTH_CLIENT_ID: \$\{\{ vars\.STG_GOOGLE_OAUTH_CLIENT_ID \}\}/);
  assert.match(workflow, /staging must not reuse the production Google OAuth client ID/);
  assert.match(workflow, /NEXT_PUBLIC_GOOGLE_CLIENT_ID=\$\{GOOGLE_OAUTH_CLIENT_ID\}/);
  assert.match(workflow, /GOOGLE_OAUTH_CLIENT_ID=\$\{GOOGLE_OAUTH_CLIENT_ID\}/);
  assert.doesNotMatch(workflow, /ALLOW_BASIC_ONLY_AUTH/);
});

test("frontend and deploy script do not silently fall back to production Google OAuth", () => {
  const dockerfile = read("frontend/Dockerfile");
  const deployScript = read("scripts/deploy_web_with_checks.sh");

  assert.match(dockerfile, /^ARG NEXT_PUBLIC_GOOGLE_CLIENT_ID=$/m);
  assert.doesNotMatch(deployScript, /DEFAULT_GOOGLE_CLIENT_ID/);
  assert.match(
    deployScript,
    /GOOGLE_CLIENT_ID is required/,
  );
});

test("login and API client expose no Basic authentication path", () => {
  const login = read("frontend/src/pages/login.tsx");
  const apiClient = read("frontend/src/services/apiClient.ts");

  assert.doesNotMatch(login, /Basic認証|Username|Password|encodeBasic/);
  assert.doesNotMatch(apiClient, /setBasicAuth|`Basic /);
});

test("deploy verification uses ephemeral Google OIDC and keeps positive safety gates", () => {
  const stgWorkflow = read(".github/workflows/deploy-stg.yml");
  const prodWorkflow = read(".github/workflows/deploy-prod.yml");
  const workerDeploy = read("scripts/deploy_worker_prod_with_checks.sh");
  const webDeploy = read("scripts/deploy_web_with_checks.sh");
  const predeploy = read("scripts/predeploy_env_checks.sh");

  assert.match(stgWorkflow, /id: auth-backend[\s\S]*token_format: id_token[\s\S]*id_token_audience: \$\{\{ env\.GOOGLE_OAUTH_CLIENT_ID \}\}[\s\S]*id_token_include_email: true/);
  assert.match(stgWorkflow, /DEPLOY_ID_TOKEN: \$\{\{ steps\.auth-backend\.outputs\.id_token \}\}/);
  assert.match(stgWorkflow, /id: auth-frontend[\s\S]*token_format: id_token[\s\S]*id_token_audience: \$\{\{ env\.GOOGLE_OAUTH_CLIENT_ID \}\}[\s\S]*id_token_include_email: true/);
  assert.match(stgWorkflow, /DEPLOY_ID_TOKEN: \$\{\{ steps\.auth-frontend\.outputs\.id_token \}\}/);
  assert.equal((stgWorkflow.match(/DEPLOY_ID_TOKEN:/g) || []).length, 2);
  assert.match(prodWorkflow, /id: auth-backend[\s\S]*token_format: id_token[\s\S]*id_token_audience: \$\{\{ env\.GOOGLE_OAUTH_CLIENT_ID \}\}[\s\S]*id_token_include_email: true/);
  assert.match(prodWorkflow, /DEPLOY_ID_TOKEN: \$\{\{ steps\.auth-backend\.outputs\.id_token \}\}/);
  assert.match(prodWorkflow, /id: auth-frontend[\s\S]*token_format: id_token[\s\S]*id_token_audience: \$\{\{ env\.GOOGLE_OAUTH_CLIENT_ID \}\}[\s\S]*id_token_include_email: true/);
  assert.match(prodWorkflow, /DEPLOY_ID_TOKEN: \$\{\{ steps\.auth-frontend\.outputs\.id_token \}\}/);
  assert.match(prodWorkflow, /id: auth-db[\s\S]*token_format: id_token[\s\S]*id_token_audience: \$\{\{ env\.GOOGLE_OAUTH_CLIENT_ID \}\}[\s\S]*id_token_include_email: true/);
  assert.match(prodWorkflow, /DEPLOY_ID_TOKEN: \$\{\{ steps\.auth-db\.outputs\.id_token \}\}/);
  assert.match(prodWorkflow, /--deploy-verification-token "\$DEPLOY_ID_TOKEN"/);
  assert.equal((prodWorkflow.match(/DEPLOY_ID_TOKEN:/g) || []).length, 3);
  assertOidcContract(stgWorkflow, [
    { jobName: "restore-ocr-selection", id: "auth", provider: "${{ secrets.GCP_WORKLOAD_IDENTITY_PROVIDER }}", serviceAccount: "${{ secrets.GCP_DEPLOY_SERVICE_ACCOUNT }}" },
    { jobName: "rehearse-retained-worker", id: "auth", provider: "${{ secrets.GCP_WORKLOAD_IDENTITY_PROVIDER }}", serviceAccount: "${{ secrets.GCP_DEPLOY_SERVICE_ACCOUNT }}", audience: "${{ env.WORKER_URL }}", healthOnly: true },
    { jobName: "deploy-backend", id: "auth-backend", provider: "${{ secrets.GCP_WORKLOAD_IDENTITY_PROVIDER }}", serviceAccount: "${{ secrets.GCP_DEPLOY_SERVICE_ACCOUNT }}" },
    { jobName: "deploy-frontend", id: "auth-frontend", provider: "${{ secrets.GCP_WORKLOAD_IDENTITY_PROVIDER }}", serviceAccount: "${{ secrets.GCP_DEPLOY_SERVICE_ACCOUNT }}" },
  ]);
  assertOidcContract(prodWorkflow, [
    { jobName: "online-production", id: "auth", provider: "${{ secrets.GCP_WORKLOAD_IDENTITY_PROVIDER_PROD }}", serviceAccount: "${{ secrets.GCP_DEPLOY_SERVICE_ACCOUNT_PROD }}" },
    { jobName: "prod-db-bootstrap-gate", id: "auth-db", provider: "${{ secrets.GCP_WORKLOAD_IDENTITY_PROVIDER_PROD }}", serviceAccount: "${{ secrets.GCP_DEPLOY_SERVICE_ACCOUNT_PROD }}" },
    { jobName: "deploy-backend", id: "auth-backend", provider: "${{ secrets.GCP_WORKLOAD_IDENTITY_PROVIDER_PROD }}", serviceAccount: "${{ secrets.GCP_DEPLOY_SERVICE_ACCOUNT_PROD }}" },
    { jobName: "deploy-frontend", id: "auth-frontend", provider: "${{ secrets.GCP_WORKLOAD_IDENTITY_PROVIDER_PROD }}", serviceAccount: "${{ secrets.GCP_DEPLOY_SERVICE_ACCOUNT_PROD }}" },
  ]);
  assert.match(prodWorkflow, /test "\$EVENT_NAME" = "workflow_dispatch"/);
  assert.match(prodWorkflow, /test "\$ACTOR" = "\$OWNER"/);
  assert.match(prodWorkflow, /test "\$PRODUCTION_CONFIRMATION" = "DEPLOY_PRODUCTION"/);
  assert.equal(yaml.load(prodWorkflow).jobs["online-production"].environment, "production");
  assert.match(stgWorkflow, /bash scripts\/bootstrap_automation_user\.sh stg/);
  const jobs = yaml.load(stgWorkflow).jobs;
  assert.equal(jobs["restore-ocr-selection"].needs, "source-gate");
  assert.equal(jobs["restore-ocr-selection"].if, "inputs.mode == 'restore-ocr-selection'");
  const backendChanged = "needs.source-gate.outputs.backend_changed == 'true'";
  assert.deepEqual(jobs["menu-master-migration"].needs, ["source-gate", "automation-bootstrap", "build-backend"]);
  assert.equal(jobs["menu-master-migration"].if, backendChanged);
  assert.ok(jobs["menu-master-migration"].steps.some(step =>
    step.run === "uv run --project backend --extra dev --frozen python scripts/run_stg_schema_adoption.py"));
  assert.ok(jobs["menu-master-migration"].steps.some(step =>
    step.run === "uv run --project backend --extra dev --frozen python scripts/run_stg_runtime_schema_preflight.py"));
  assert.deepEqual(jobs["build-backend"].needs, ["source-gate"]);
  assert.equal(jobs["build-backend"].if, backendChanged);
  assert.deepEqual(jobs["deploy-backend"].needs, ["deploy-portal-auth", "source-gate", "build-backend", "menu-master-migration"]);
  assert.equal(jobs["deploy-backend"].if, backendChanged);
  assert.deepEqual(jobs["deploy-frontend"].needs, ["deploy-portal-auth", "source-gate", "automation-bootstrap", "build-frontend", "build-agent", "deploy-backend", "menu-master-migration"]);
  assert.equal(jobs["deploy-frontend"].if.replace(/\s+/g, " ").trim(),
    "always() && !failure() && !cancelled() && needs.source-gate.result == 'success' && needs.deploy-portal-auth.result == 'success' && needs.source-gate.outputs.frontend_changed == 'true' && " +
    "needs.build-frontend.result == 'success' && needs.build-agent.result == 'success' && (needs.source-gate.outputs.backend_changed == 'false' || " +
    "(needs.automation-bootstrap.result == 'success' && needs.menu-master-migration.result == 'success' && needs.deploy-backend.result == 'success'))");
  assert.deepEqual(jobs["build-agent"].needs, ["source-gate", "build-backend"]);
  assert.deepEqual(jobs["build-agent"].permissions, {contents: "read", "id-token": "write"});
  const agentAuth = jobs["build-agent"].steps.filter(step => step.uses === "google-github-actions/auth@v3");
  assert.equal(agentAuth.length, 1);
  assert.equal(agentAuth[0].with.workload_identity_provider, "${{ secrets.GCP_WORKLOAD_IDENTITY_PROVIDER }}");
  assert.equal(agentAuth[0].with.service_account, "${{ secrets.GCP_DEPLOY_SERVICE_ACCOUNT }}");
  assert.match(prodWorkflow, /python scripts\/portal_automation_db_bootstrap\.py/);
  for (const workflow of [stgWorkflow, prodWorkflow]) {
    assert.doesNotMatch(workflow, /register_automation_user\.py/);
  }
  for (const script of [workerDeploy, webDeploy]) {
    assert.match(script, /if \[\[ -n "\$\{DEPLOY_ID_TOKEN:-\}" \]\]/);
    assert.match(script, /active_account="\$\(gcloud config get-value account/);
    assert.match(script, /if \[\[ "\$\{active_account\}" == "\$\{GOOGLE_IDENTITY_SERVICE_ACCOUNT\}" \]\]/);
    assert.match(script, /gcloud auth print-identity-token[\s\S]*--include-email[\s\S]*--audiences=/);
    assert.match(script, /gcloud auth print-identity-token[\s\S]*--impersonate-service-account=[\s\S]*--include-email[\s\S]*--audiences=/);
    assert.match(script, /Authorization: Bearer \$\{DEPLOY_ID_TOKEN\}/);
    assert.doesNotMatch(script, /curl -sS -u|OPERATOR_PASSWORD/);
  }
  assert.match(workerDeploy, /check_ocr_sheet_quality_gate\.py/);
  assert.match(workerDeploy, /check_worker_surface_parity\.py/);
  assert.match(workerDeploy, /check_worker_web_surface_consistency\.py/);
  assert.match(workerDeploy, /\$\{WEB_URL\}\/api\/auth\/me/);
  assert.doesNotMatch(workerDeploy, /\$\{CURRENT_SERVICE_URL\}\/portal\/auth\/me\?system=hospital/);
  assert.match(workerDeploy, /\$\{SERVICE_URL\}\/portal\/auth\/me\?system=hospital/);
  assert.match(workerDeploy, /CI verification identity must be registered, active, and granted hospital access/);
  assert.match(predeploy, /check_predeploy_system_status\.py/);
  assert.match(predeploy, /worker_orders_unauthenticated/);
});

test("new users receive no automatic system grants", () => {
  const usersPage = read("frontend/src/pages/admin/users.tsx");
  assert.match(usersPage, /const emptyUser = \(\): User => \([\s\S]*systems: \[\]/);
  assert.doesNotMatch(usersPage, /systems: \["hospital", "shift", "school-lunch"\]/);
});

test("Secret Manager migration defaults to retaining legacy access for phase one", () => {
  const module = read("infra/terraform/modules/cloudrun/main.tf");
  const stgExample = read("infra/terraform/envs/stg/terraform.tfvars.example");
  const prodExample = read("infra/terraform/envs/prod/terraform.tfvars.example");
  assert.match(module, /variable "retain_legacy_project_secret_accessor"[\s\S]*default\s*= true/);
  assert.match(module, /var\.retain_legacy_project_secret_accessor \?/);
  assert.match(stgExample, /retain_legacy_project_secret_accessor = true/);
  assert.match(prodExample, /retain_legacy_project_secret_accessor = true/);
});

test("existing opener policy is preserved while human login uses same-tab redirect", () => {
  const nextConfig = read("frontend/next.config.js");

  assert.match(nextConfig, /key: "Cross-Origin-Opener-Policy"/);
  assert.match(nextConfig, /value: "same-origin-allow-popups"/);
  assert.match(read("frontend/src/pages/login.tsx"), /ux_mode: "redirect"/);
});

for (const stage of ['stg', 'prod']) test(stage + " session settings use approved explicit lifetimes in worker and both web transports", () => {
  const source = read(`.github/workflows/deploy-${stage}.yml`);
  const workflow = yaml.load(source);
  assert.equal(workflow.env.PORTAL_PUBLIC_ORIGIN, workflow.env.WEB_URL);
  assert.equal(workflow.env.PORTAL_SESSION_ABSOLUTE_SECONDS, "604800");
  assert.equal(workflow.env.PORTAL_SESSION_IDLE_SECONDS, "86400");
  assert.equal(workflow.env.PORTAL_LOGIN_TTL_SECONDS, "300");
  const deploy = workflow.jobs["deploy-backend"].steps.find(step => step.name === `Deploy worker-${stage}`).run;
  for (const key of ["PORTAL_PUBLIC_ORIGIN", "PORTAL_SESSION_ABSOLUTE_SECONDS", "PORTAL_SESSION_IDLE_SECONDS", "PORTAL_LOGIN_TTL_SECONDS"]) {
    assert.ok(deploy.includes(key + "=${" + key + "}"));
  }
  const web = read("scripts/deploy_web_with_checks.sh");
  assert.match(web, /if \[\[ "\$WEB_SERVICE" == "web-stg" \|\| "\$WEB_SERVICE" == "web-prod" \]\]/);
  assert.match(web, /UPDATE_ENVS="PORTAL_PUBLIC_ORIGIN=\$PORTAL_PUBLIC_ORIGIN"/);
  assert.match(web, /WEB_SESSION_ARGS=\(--update-env-vars="\$UPDATE_ENVS"\)/);
  assert.match(web, /gcloud run deploy[^\n]*"\$\{WEB_SESSION_ARGS\[@\]\}"/);
  const sidecar = read("scripts/configure_private_agent.py");
  assert.match(sidecar, /front_env\['PORTAL_PUBLIC_ORIGIN'\]=value\('PORTAL_PUBLIC_ORIGIN',portal_origin\)/);
  assert.match(sidecar, /portal_origin=os.environ\['PORTAL_PUBLIC_ORIGIN'\]/);
});
