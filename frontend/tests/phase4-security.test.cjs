const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const config = require('../next.config.js');
const read = file => fs.readFileSync(path.join(__dirname, '../src', file), 'utf8');
test('global security headers allow same-origin PDF and Google login', async () => {
  const rules = await config.headers();
  const headers = Object.fromEntries(rules.find(rule => rule.source === '/:path*').headers.map(({key,value})=>[key,value]));
  assert.equal(headers['X-Content-Type-Options'], 'nosniff');
  assert.match(headers['Content-Security-Policy'], /frame-src 'self' blob: https:\/\/accounts.google.com/);
  assert.match(headers['Content-Security-Policy'], /frame-ancestors 'self'/);
});
test('portal routes precede generic proxy', async () => {
  const old = process.env.PORTAL_AUTH_PROXY_TARGET;
  process.env.PORTAL_AUTH_PROXY_TARGET = 'https://portal.invalid';
  try {
    const { beforeFiles } = await config.rewrites();
    assert.equal(beforeFiles[0].destination, 'https://portal.invalid/portal/:path*');
    assert.equal(beforeFiles[1].source, '/api/hospital/portal/:path*');
  } finally { if (old === undefined) delete process.env.PORTAL_AUTH_PROXY_TARGET; else process.env.PORTAL_AUTH_PROXY_TARGET=old; }
});
test('browser credentials stay in cookies and automation bootstraps both services', () => {
  const api = read('services/apiClient.ts');
  assert.doesNotMatch(api, /auth_header|setBearerToken/);
  assert.match(api, /withCredentials: true/);
  assert.match(api, /X-Sawa-CSRF/);
  const automation = read('pages/auth/automation.tsx');
  for (const system of ['shift','school-lunch']) assert.ok(automation.includes(`/${system}/api/backend/shared-auth/me`));
  assert.doesNotMatch(automation, /setBearerToken|sessionStorage/);
});
