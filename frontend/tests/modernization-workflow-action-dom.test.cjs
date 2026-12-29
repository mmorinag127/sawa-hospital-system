const test = require('node:test');
const assert = require('node:assert/strict');
const { mount, transport, deferred } = require('./helpers/modernization-react-dom.cjs');

// Mounted production UI + synthetic HTTP/session only. These are NOT OCR, PDF,
// backend ownership/receipt validation, PG, operator, browser or live-flow proofs.
// Shapes: WorkflowV2/InspectionPayload/SheetAutoEditResult in workflow-v2.tsx;
// build_sheet_from_selected_ocr/get_sheet_auto_edit_job server serializers;
// qty fields match test_modernization_explicit_ocr_quantity_contract.py FIELDS.
const ORDER = 'synthetic-order', OTHER = 'synthetic-order-B', PDF = 'pdf-A';
const SELECTED = 'evidence-A', NEXT = 'evidence-B', JOB = 'auto-edit-A';
const BASE = `/orders/${ORDER}/workflow-v2`;
const clone = value => JSON.parse(JSON.stringify(value));
const fields = ['date', 'daypart', 'category', 'menu_name',
  'qty.regular_x', 'qty.no_meat_x', 'qty.no_fish_x', 'qty.staff_x'];
const RAW = ['7', '0', '?', ''];
const CLEAN = ['7', '0', '', ''];
const NUMERIC = ['7', '0', '9', ''];
const checks = { anomaly_review: { confirmed: true }, sheet_review: { confirmed: true } };
const status = { anomaly_review_confirmed: true, sheet_review_confirmed: true, ready: true };
const warning = { type: 'quantity', row_index: 0, col_index: 4, field: fields[4],
  value: '7', suggested_value: '8', severity: 'medium', message: 'synthetic warning' };
const sheet = (quantities = ['2', '0', '', '']) => ({ fields, header: fields,
  rows: [['2026/3/2', '昼', '主菜', 'Operator menu', ...quantities]],
  base_evidence_run_id: SELECTED, selected_ocr_result_id: SELECTED,
  template_version_id: 'template-version-A', source: 'workflow_v2_selected_ocr_projection',
  unknown: { zero: 0, nullable: null } });
const columns = fields.map((field, index) => ({ index, source_index: index,
  role: field.startsWith('qty.') ? 'quantity' : field, header: field, name: field,
  ...(field.startsWith('qty.') ? { diet_type: ['regular', 'no_meat', 'no_fish', 'staff'][index - 4], area_id: 'X' } : {}) }));
const resolvedConfig = { fax_template_id: 'template-A', fax_template_ids: ['template-A'],
  facility_template_id: 'facility-template-A', fax_template: { columns } };
const facilityConfig = (workflow) => ({ source: 'canonical_json', order_id: workflow.order_id,
  facility_id: workflow.facility_id, week_start: workflow.week_start, week_end: workflow.week_end,
  template_version_id: workflow.template_version_id, config: clone(resolvedConfig) });
function probeFor() {
  return { component: 'OrderWorkflowV2Page', bindings: [
    'workflow', 'workflowRevisionRef', 'effectiveSelectedDocumentId', 'contextFacilityResolution',
    'sheetPayload', 'sheetDirty', 'sheetDirtyRef', 'sheetEditGenerationRef', 'pendingSheetCellEditsRef',
    'preSaveChecks', 'preSaveStatus', 'localAnomalyReview', 'sheetAutoEditResult', 'sheetAutoEditJobInputRef',
    'busy', 'message', 'error', 'visibleStep', 'facilityTemplateMessage', 'facilityTemplateSaving',
    'facilityTemplateColumnDraft', 'expandedCellCopyMode', 'expandedCellCopySaving',
    'confirmContext', 'runOcr', 'selectOcr', 'deleteOcr', 'generateSheetFromSelectedOcr',
    'proposeSheetAutoEdit', 'dismissSingleAnomalyWarning', 'saveSheet', 'runBagging',
    'runAnomalyReview', 'showSheetReview', 'finalConfirm', 'saveFacilityTemplateColumns',
    'updateExpandedCellCopyMode', 'refreshAll', 'updateSheetCell', 'setSelectedDocumentId',
    'setBusy', 'setMessage', 'setError', 'setVisibleStep', 'editorVersion', 'runAction',
    'ocrResults', 'inspection', 'applyWeekValue', 'flushPendingSheetCellEdits',
  ] };
}
function fixture() {
  const t = transport();
  const state = { workflow: { order_id: ORDER, revision: 7, state: 'sheet_saved', navigation: {step: 4, scope: 'output'},
    selected_ocr_result_id: SELECTED, saved_sheet_id: 'saved-A', output_bundle_id: 'output-A',
    facility_id: 'facility-A', week_start: '2026-03-02', week_end: '2026-03-08',
    template_id: 'template-A', template_version_id: 'template-version-A',
    expanded_cell_copy_mode: 'auto', blockers: [], warnings: [],
    menu_amount_resolution: { status: 'resolved', affected_lines: [] } }, saved: sheet() };
  const workflow = (id = ORDER) => ({ ...clone(state.workflow), order_id: id });
  const command = (patch = {}, extra = {}) => {
    state.workflow = { ...state.workflow, ...patch, revision: state.workflow.revision + 1 };
    return { data: { workflow: workflow(), ...clone(extra) } };
  };
  t.on('get', '/auth/me', () => ({ data: { role: 'operator' } }));
  t.on('get', '/facilities', () => ({ data: { source: 'canonical_json', revision: 'synthetic-master',
    facilities: [{ id: 'facility-A', name: 'Synthetic authored facility' }] } }));
  for (const id of [ORDER, OTHER]) {
    const root = `/orders/${id}/workflow-v2`;
    t.on('get', `${root}/facility-config`, () => ({ data: facilityConfig(workflow(id)) }));
    t.on('get', root, () => ({ data: workflow(id) }));
    const candidateResults = () => [SELECTED, NEXT].map(ocr_result_id => ({
      ocr_result_id, status: 'completed', selected: ocr_result_id === state.workflow.selected_ocr_result_id,
    }));
    t.onWorkflowInspection(`${root}/display?scope=summary`, () => ({ data: { workflow: workflow(id),
      ocr_candidates: require('./helpers/ocr-candidates.cjs')(id, candidateResults(), workflow(id)),
      pre_save_checks: clone(checks), pre_save_status: clone(status),
      anomaly_review: { warnings: [clone(warning)] },
      saved_sheet: state.saved ? { saved_sheet_id: 'saved-A',
        source_ocr_result_id: state.workflow.selected_ocr_result_id, sheet: clone(state.saved) } : null } }));
    t.on('get', `/orders/${id}`, () => ({ data: { id,
      menu_amount_resolution: { status: 'resolved', affected_lines: [] },
      current_version: { document_id: PDF }, versions: [
        { document_id: PDF, version_no: 1, is_current: true },
        { document_id: 'pdf-B', version_no: 2, is_current: false },
      ] } }));
    t.on('get', `/orders/${id}/week-options`, () => ({ data: { options: [{
      week_id: '2026-03@2026-03-02~2026-03-08', label: '2026-03-02 / 2026-03-08',
      date_from: '2026-03-02', date_to: '2026-03-08', selected: true,
    }] } }));
    t.on('get', `/orders/${id}/document`, () => ({ data: new Blob(['synthetic transport bytes, NOT PDF proof']) }));
  }
  const source = () => ({ data: { order_id: ORDER, selected_ocr_result_id: SELECTED,
    sheet: sheet(RAW), target_cell_map: [], assignment_summary: {}, blockers: [], warnings: [],
    source: 'workflow_v2_selected_ocr_projection' } });
  t.on('post', `${BASE}/sheet-source`, source);
  t.on('post', `${BASE}/context`, () => command());
  t.on('post', `${BASE}/ocr-runs`, () => command());
  t.on('post', `${BASE}/ocr-results/${NEXT}/select`, () => {
    state.saved = null;
    return command({ selected_ocr_result_id: NEXT, saved_sheet_id: null });
  });
  t.on('delete', `${BASE}/ocr-results/${NEXT}`, () => command());
  t.on('put', `${BASE}/sheet`, call => { state.saved = clone(call.body.sheet); return command(); });
  t.on('post', `${BASE}/bagging`, () => command());
  t.on('post', `${BASE}/confirm`, () => command({ state: 'confirmed' }));
  for (const path of ['anomaly-review', 'anomaly-review/dismiss', 'review-confirm']) {
    t.on('post', `${BASE}/sheet/${path}`, () => command({}, {
      anomaly_review: { warnings: [] }, pre_save_checks: checks, pre_save_status: status,
    }));
  }
  t.on('post', `${BASE}/sheet/auto-edit`, () => command({}, { job: { job_id: JOB,
    order_id: ORDER, status: 'running', workflow_completion_revision: state.workflow.revision + 1 } }));
  t.on('put', `${BASE}/facility-template-columns`, () => {
    state.saved = null;
    return command({ selected_ocr_result_id: null, saved_sheet_id: null }, {
      resolved_config: resolvedConfig, ocr_results_cleared: 2,
    });
  });
  t.on('put', `${BASE}/expanded-cell-copy-mode`, call => {
    state.saved = null;
    const patch = { expanded_cell_copy_mode: call.body.mode, saved_sheet_id: null };
    return command(patch, { expanded_cell_copy_mode: patch.expanded_cell_copy_mode,
      selected_ocr_result_id: state.workflow.selected_ocr_result_id });
  });
  return { t, state, workflow, command, source };
}
async function setup() {
  const f = fixture(), probe = probeFor();
  const h = await mount('src/pages/orders/[id]/workflow-v2.tsx', {
    api: f.t.api, probe, route: `/orders/${ORDER}/workflow-v2`,
  });
  try {
    await h.waitFor(() => probe.current?.workflow?.revision === 7
      && probe.current.effectiveSelectedDocumentId === PDF
      && probe.current.contextFacilityResolution.status === 'ready',
    'transport-derived workflow and selected PDF');
    // View navigation only; no ownership/CAS/validation state is injected.
    await h.settle(() => probe.current.setVisibleStep(3));
    await h.waitFor(() => probe.current.sheetPayload && probe.current.facilityTemplateColumnDraft.length === fields.length,
      'sheet and authored facility columns after opening the editor');
    return { ...f, h, probe };
  } catch (error) { await h.close(); throw error; }
}
async function start(h, action) {
  let promise;
  await h.settle(() => { promise = action(); assert.ok(promise?.then, 'actual async callback entered');
    promise.then(() => {}, () => {}); });
  return { promise };
}
const calls = (f, method, path) => f.t.calls.filter(c => c.method === method && c.url === path);

test('canonical source reads retain validation budget and show pending generation without publishing early', async () => {
  const f = await setup(), pending = deferred();
  try {
    for (const call of f.t.calls.filter(call => call.url === `${BASE}/display?scope=summary`
      || call.url === `/orders/${ORDER}`)) assert.equal(call.config.timeout, 180000);
    f.t.on('post', `${BASE}/sheet-source`, () => pending.promise);
    const before = structuredClone(f.probe.current.sheetPayload);
    assert.ok(f.h.button('シート作成を再試行').disabled, 'saved sheet cannot be regenerated from the UI');
    await start(f.h, () => f.probe.current.generateSheetFromSelectedOcr());
    assert.ok(f.h.button('原本を検証してシート生成中...').disabled);
    assert.deepEqual(f.probe.current.sheetPayload, before);
    assert.equal(calls(f, 'post', `${BASE}/sheet-source`).at(-1).config.timeout, 180000);
    await f.h.settle(() => pending.resolve(f.source()));
    await f.h.waitFor(() => !f.probe.current.busy);
    assert.deepEqual(f.probe.current.sheetPayload.rows[0].slice(4), CLEAN);
    assert.equal(calls(f, 'put', `${BASE}/sheet`).length, 0);
  } finally {await f.h.close();}
});

test('missing revision cannot poison editor bases before a later valid read', async () => {
  const f = await setup();
  try {
    const token = f.probe.current.workflowRevisionRef.current;
    const context = clone(f.probe.current.editorVersion('context'));
    const mutations = f.t.calls.filter(call => call.method !== 'get').length;
    f.probe.current.workflowRevisionRef.current = null;
    assert.throws(() => f.probe.current.applyWeekValue('2026-03@2026-03-02~2026-03-08'), /注文情報を取得しています/);
    assert.deepEqual(f.probe.current.editorVersion('context'), context);
    for (const action of ['confirmContext', 'showSheetReview', 'runAnomalyReview', 'runBagging']) {
      await f.h.settle(() => f.probe.current[action]());
      assert.equal(f.probe.current.busy, '');
    }
    assert.deepEqual(f.probe.current.editorVersion('context'), context);
    assert.equal(f.probe.current.editorVersion('sheet').dirty, false);
    assert.equal(f.t.calls.filter(call => call.method !== 'get').length, mutations);
    f.probe.current.workflowRevisionRef.current = token;
    await f.h.settle(() => f.probe.current.confirmContext());
    assert.equal(calls(f, 'post', `${BASE}/context`).at(-1).config.headers['If-Match'], '"7"');
  } finally { await f.h.close(); }
});

test('canonical save preserves If-Match and timeout without an extra workflow read', async () => {
  const f = await setup();
  try {
    await f.h.click(f.h.button('確認して保存'));
    await f.h.waitFor(() => calls(f, 'put', `${BASE}/sheet`).length === 1 && !f.probe.current.busy);
    const saved = calls(f, 'put', `${BASE}/sheet`)[0];
    assert.equal(saved.config.timeout, 180000);
    assert.equal(saved.config.headers['If-Match'], '"7"');
    assert.equal(calls(f, 'get', BASE).length, 0);
    assert.deepEqual(saved.body.sheet.rows[0].slice(4), ['2', '0', '', '']);
  } finally {await f.h.close();}
});

test('combined read preserves dirty quantities and excludes sidecar from displayed inspection', async () => {
  const f = await setup();
  try {
    assert.equal(calls(f, 'get', `${BASE}/ocr-results`).length, 0);
    assert.ok(calls(f, 'get', `${BASE}/display?scope=initial`).length > 0);
    assert.equal(Object.hasOwn(f.probe.current.inspection, 'ocr_candidates'), false);
    await f.h.settle(() => f.probe.current.updateSheetCell(0, 4, '19'));
    await f.h.settle(() => f.probe.current.refreshAll());
    assert.equal(f.probe.current.pendingSheetCellEditsRef.current.get('0:4').value, '19');
    await f.h.settle(() => f.probe.current.flushPendingSheetCellEdits());
    await f.h.settle(() => f.probe.current.refreshAll());
    assert.equal(f.probe.current.sheetPayload.rows[0][4], '19');
    assert.equal(f.probe.current.sheetDirty, true);
    assert.equal(f.probe.current.ocrResults.length, 2);
  } finally { await f.h.close(); }
});

for (const candidate of [undefined, null, {}, {order_id: OTHER, results: []},
  { ...require('./helpers/ocr-candidates.cjs')(ORDER), hidden_template_mismatch_result_count: -1 }]) {
  test(`invalid requested candidate scope ${JSON.stringify(candidate)} rejects without adoption/fallback`, async () => {
    const f = await setup();
    try {
      const before = snapshot(f), results = f.probe.current.ocrResults;
      f.t.onWorkflowInspection(`${BASE}/display?scope=summary`, () => ({data: {workflow: clone(f.state.workflow), ocr_candidates: candidate}}));
      await f.h.settle(async () => {
        await assert.rejects(f.probe.current.refreshAll(() => true, null, publish => publish(), "ocr"), /OCR候補の読取応答が不正/);
      });
      unchanged(f, before);
      assert.equal(f.probe.current.ocrResults, results);
      assert.equal(calls(f, 'get', `${BASE}/ocr-results`).length, 0);
    } finally { await f.h.close(); }
  });
}

for (const boundary of ['order', 'pdf', 'auth', 'route', 'week']) {
  test(`combined sidecar late malformed response after ${boundary} cannot adopt or throw`, async () => {
    const f = await setup(), pending = deferred();
    try {
      const successor = await f.t.api.get(`${BASE}/display?scope=summary`);
      let first = true;
      f.t.onWorkflowInspection(`${BASE}/display?scope=summary`, () => {
        if (first) { first = false; return pending.promise; }
        return successor;
      });
      const operation = await start(f.h, () => f.probe.current.refreshAll());
      if (boundary === 'week') await f.h.settle(() => f.probe.current.applyWeekValue('2026-04@2026-04-01~2026-04-07'));
      else await retire(f, boundary);
      const before = snapshot(f);
      await f.h.settle(() => pending.resolve({data: {ocr_candidates: null}}));
      await operation.promise;
      unchanged(f, before);
    } finally { await f.h.close(); }
  });
}
function snapshot(f) {
  const p = f.probe.current;
  return { sheet: p.sheetPayload, workflow: p.workflow, revision: clone(p.workflowRevisionRef.current),
    checks: p.preSaveChecks, status: p.preSaveStatus, ai: p.sheetAutoEditResult,
    anomaly: p.localAnomalyReview, busy: p.busy, message: p.message, error: p.error,
    step: p.visibleStep, route: f.h.nav.router.asPath };
}
function unchanged(f, before) {
  const p = f.probe.current;
  assert.equal(p.sheetPayload, before.sheet); assert.equal(p.workflow, before.workflow);
  assert.deepEqual(clone(p.workflowRevisionRef.current), before.revision);
  assert.equal(p.preSaveChecks, before.checks); assert.equal(p.preSaveStatus, before.status);
  assert.equal(p.sheetAutoEditResult, before.ai); assert.equal(p.localAnomalyReview, before.anomaly);
  assert.equal(p.message, before.message); assert.equal(p.error, before.error);
  assert.equal(p.visibleStep, before.step); assert.equal(f.h.nav.router.asPath, before.route);
  if (before.busy === 'successor-busy') assert.equal(p.busy, before.busy);
  assert.ok(f.h.document.body.textContent.includes(before.message), 'owned feedback remains rendered');
}
async function feedback(f) {
  await f.h.settle(() => { f.probe.current.setMessage('owned successor feedback');
    f.probe.current.setError('owned successor error'); });
}
async function retire(f, boundary) {
  const { h, probe } = f;
  if (boundary === 'auth') await h.session(false);
  else if (boundary === 'session') await h.session(true);
  else if (boundary === 'selected') await h.settle(() => probe.current.selectOcr(NEXT));
  else if (boundary === 'operation') await h.settle(() => probe.current.showSheetReview());
  else if (boundary === 'input') {
    const input = h.document.querySelector('[data-sheet-row="0"][data-sheet-col="4"]');
    await h.change(input, '19');
    assert.equal(probe.current.pendingSheetCellEditsRef.current.get('0:4').value, '19');
  }
  else if (boundary === 'order') {
    await h.settle(() => { h.nav.router.events.emit('routeChangeStart', `/orders/${OTHER}/workflow-v2`);
      h.nav.router.asPath = `/orders/${OTHER}/workflow-v2`; h.nav.router.query.id = OTHER; });
    await h.render();
    await h.waitFor(() => probe.current.workflow?.order_id === OTHER, 'committed successor order');
  } else await h.settle(() => {
    if (boundary === 'route') h.nav.router.events.emit('routeChangeStart', '/orders');
    else if (boundary === 'pdf') probe.current.setSelectedDocumentId('pdf-B');
    else if (boundary === 'busy') probe.current.setBusy('successor-busy');
    else throw new Error(`unknown boundary ${boundary}`);
  });
  await feedback(f);
}
async function settleOld(f, pending, operation, outcome, value) {
  await f.h.settle(() => outcome === 'success' ? pending.resolve(value)
    : pending.reject(new Error('obsolete synthetic transport failure')));
  await operation.promise;
}

test('owned sheet-source separates uncertain original from numeric cells without stopping the editor', async () => {
  const f = await setup();
  try {
    await f.h.settle(() => f.probe.current.generateSheetFromSelectedOcr());
    assert.deepEqual(clone(f.probe.current.sheetPayload.rows[0].slice(4)), CLEAN);
    assert.equal(f.probe.current.sheetPayload.quantity_ocr_review[0].raw_text, '?');
    assert.deepEqual(clone(f.probe.current.sheetPayload.unknown), { zero: 0, nullable: null });
    assert.equal(f.probe.current.sheetDirty, true); assert.equal(f.probe.current.busy, '');
    const inputs = fields.slice(4).map((_, index) => f.h.document.querySelector(`[data-sheet-row="0"][data-sheet-col="${index + 4}"]`));
    assert.ok(inputs.every(Boolean)); assert.deepEqual(inputs.map(input => input.value), CLEAN);
    assert.equal(inputs[2].value, '');
    assert.equal(inputs[2].placeholder, '');
    assert.match(inputs[2].getAttribute('aria-label'), /要確認数量/);
    assert.ok(Array.from(inputs[2].closest('td').querySelectorAll('button')).some(button =>
      button.textContent === '空欄として確定'));
    assert.match(f.h.document.body.textContent, /選択OCRからシートを生成しました/);
  } finally { await f.h.close(); }
});
for (const resolution of ['number', 'blank'])
test(`uncertain original survives ${resolution} resolution, save and reload without guessed quantities`, async () => {
  const f = await setup();
  try {
    await f.h.settle(() => f.probe.current.generateSheetFromSelectedOcr());
    await f.h.settle(() => f.probe.current.runBagging());
    assert.equal(calls(f, 'post', `${BASE}/bagging`).length, 0);
    assert.match(f.probe.current.error, /未確定の数量/);
    await f.h.settle(() => f.probe.current.setVisibleStep(3));
    if (resolution === 'number') {
      const input = f.h.document.querySelector('[data-sheet-row="0"][data-sheet-col="6"]');
      await f.h.change(input, '11月20日');
      assert.equal(input.value, '');
      await f.h.change(input, '9');
      await f.h.settle(() => f.probe.current.flushPendingSheetCellEdits());
    } else {
      const button = [...f.h.document.querySelectorAll('button')].find(item => item.textContent.trim() === '空欄として確認');
      assert.ok(button);
      await f.h.settle(() => button.click());
    }
    await f.h.settle(() => f.probe.current.runAnomalyReview());
    await f.h.settle(() => f.probe.current.showSheetReview());
    await f.h.settle(() => f.probe.current.saveSheet());
    assert.equal(calls(f, 'put', `${BASE}/sheet`).length, 1, f.probe.current.error);
    await f.h.settle(() => f.probe.current.refreshAll());
    assert.equal(f.probe.current.sheetPayload.rows[0][6], resolution === 'number' ? '9' : '');
    assert.equal(f.probe.current.sheetPayload.quantity_ocr_review[0].raw_text, '?');
    assert.equal(f.probe.current.sheetPayload.quantity_ocr_review[0].confirmed_blank, resolution === 'blank');
    assert.equal(f.state.saved.quantity_ocr_review[0].raw_text, '?');
    assert.equal(f.probe.current.sheetDirty, false);
  } finally { await f.h.close(); }
});
for (const boundary of ['route', 'order', 'pdf', 'auth', 'session', 'selected', 'input', 'operation', 'busy'])
for (const outcome of ['success', 'error']) test(`sheet-source late ${outcome} after independent ${boundary} cannot adopt/feedback/navigate`, async () => {
  const f = await setup(), pending = deferred(); let operation;
  try {
    f.t.on('post', `${BASE}/sheet-source`, () => pending.promise);
    operation = await start(f.h, () => f.probe.current.generateSheetFromSelectedOcr());
    assert.equal(calls(f, 'post', `${BASE}/sheet-source`).length, 1);
    await retire(f, boundary); const before = snapshot(f);
    await settleOld(f, pending, operation, outcome, f.source());
    unchanged(f, before);
    if (boundary === 'input') assert.equal(f.probe.current.pendingSheetCellEditsRef.current.get('0:4').value, '19');
  } finally { pending.resolve(f.source()); if (operation) await operation.promise; await f.h.close(); }
});
for (const identity of ['foreign-order', 'missing-order', 'foreign-evidence', 'missing-evidence'])
test(`sheet-source ${identity} visible refusal keeps authored sheet`, async () => {
  const f = await setup();
  try {
    const before = f.probe.current.sheetPayload, response = f.source();
    if (identity === 'foreign-order') response.data.order_id = OTHER;
    if (identity === 'missing-order') delete response.data.order_id;
    if (identity === 'foreign-evidence') response.data.selected_ocr_result_id = NEXT;
    if (identity === 'missing-evidence') delete response.data.selected_ocr_result_id;
    f.t.on('post', `${BASE}/sheet-source`, () => response);
    await f.h.settle(() => f.probe.current.generateSheetFromSelectedOcr());
    assert.equal(f.probe.current.sheetPayload, before); assert.equal(f.probe.current.sheetDirty, false);
    assert.match(f.probe.current.error, /一致しないシート/);
    assert.ok(f.h.document.body.textContent.includes(f.probe.current.error));
  } finally { await f.h.close(); }
});

test('normal sheet save flushes raw inputs, rechecks edited quantities, sends exact CAS and completes own refresh', async () => {
  const f = await setup();
  try {
    const originalChecks = f.probe.current.preSaveChecks;
    for (const [index, value] of RAW.entries()) {
      await f.h.change(f.h.document.querySelector(`[data-sheet-row="0"][data-sheet-col="${index + 4}"]`), value);
    }
    assert.notEqual(f.probe.current.preSaveChecks, originalChecks);
    assert.equal(f.probe.current.preSaveStatus.anomaly_review_confirmed, undefined);
    await f.h.settle(() => f.probe.current.runAnomalyReview());
    assert.equal(calls(f, 'post', `${BASE}/sheet/anomaly-review`)[0].config.headers['If-Match'], '"7"');
    await f.h.settle(() => f.probe.current.saveSheet());
    const [put] = calls(f, 'put', `${BASE}/sheet`); assert.ok(put);
    assert.deepEqual(clone(put.body.sheet.rows[0].slice(4)), CLEAN);
    assert.equal(put.body.edited_by, 'operator'); assert.equal(put.config.headers['If-Match'], '"8"');
    assert.equal(f.probe.current.workflow.revision, 9); assert.equal(f.probe.current.sheetDirty, false);
    assert.equal(f.probe.current.visibleStep, 4); assert.equal(f.probe.current.busy, '');
    assert.match(f.h.document.body.textContent, /シートを保存しました/);
  } finally { await f.h.close(); }
});
test('sheet save uses conditional PUT directly and reads a diff on revision conflict', async () => {
  const f = await setup();
  try {
    const reads = calls(f, 'get', BASE).length;
    const prior = f.t.calls.length;
    f.t.on('put', `${BASE}/sheet`, () => {
      throw {response: {status: 409, data: {detail: {error: 'workflow_revision_conflict'}}}};
    });
    await f.h.settle(() => f.probe.current.saveSheet());
    assert.equal(calls(f, 'get', BASE).length, reads);
    assert.equal(f.t.calls[prior].method, 'put');
    assert.equal(f.t.calls[prior].config.headers['If-Match'], '"7"');
    assert.ok(f.t.calls.slice(prior + 1).some(c => c.url.startsWith(`${BASE}/display?scope=sheet`)));
    assert.match(f.probe.current.error, /入力は保持/);
  } finally { await f.h.close(); }
});
for (const boundary of ['input', 'selected'])
for (const outcome of ['success', 'error']) test(`save PUT late ${outcome} after ${boundary} stops adoption and successor dispatch`, async () => {
  const f = await setup(), pending = deferred(); let operation;
  try {
    const path = `${BASE}/sheet`;
    const initial = calls(f, 'get', BASE).length;
    f.t.on('put', path, () => pending.promise);
    operation = await start(f.h, () => f.probe.current.saveSheet());
    assert.equal(calls(f, 'get', BASE).length, initial);
    assert.equal(calls(f, 'put', path).length, 1);
    await retire(f, boundary); const before = snapshot(f);
    const reads = calls(f, 'get', BASE).length;
    await settleOld(f, pending, operation, outcome,
      { data: { workflow: { ...f.workflow(), revision: 99, selected_ocr_result_id: SELECTED } } });
    unchanged(f, before);
    assert.equal(calls(f, 'put', path).length, 1);
    assert.equal(calls(f, 'get', BASE).length, reads, 'no refresh after retired reply');
  } finally { pending.resolve({ data: {} }); if (operation) await operation.promise; await f.h.close(); }
});

const siblings = [
  ['context', 'post', '/context', p => p.confirmContext()],
  ['ocrRun', 'post', '/ocr-runs', p => p.runOcr()],
  ['ocrSelection', 'post', `/ocr-results/${NEXT}/select`, p => p.selectOcr(NEXT)],
  ['ocrDelete', 'delete', `/ocr-results/${NEXT}`, p => p.deleteOcr(NEXT)],
  ['dismiss', 'post', '/sheet/anomaly-review/dismiss', p => p.dismissSingleAnomalyWarning(warning)],
  ['anomaly', 'post', '/sheet/anomaly-review', p => p.runAnomalyReview()],
  ['review', 'post', '/sheet/review-confirm', p => p.showSheetReview()],
  ['bagging', 'post', '/bagging', p => p.runBagging()],
  ['confirm', 'post', '/confirm', p => p.finalConfirm()],
];
for (const [name, method, suffix, invoke] of siblings) {
  test(`${name} normal real callback adopts own CAS command${name === 'confirm' ? ' and navigates' : ''}`, async () => {
    const f = await setup();
    try {
      await f.h.settle(() => invoke(f.probe.current));
      const [request] = calls(f, method, BASE + suffix); assert.ok(request, 'actual command dispatched');
      assert.equal((method === 'delete' ? request.body : request.config).headers['If-Match'], '"7"');
      assert.equal(f.probe.current.workflow.revision, 8);
      if (name === 'confirm') {
        assert.deepEqual(clone(request.body), { confirmed_by: 'operator' });
        assert.equal(f.h.nav.router.asPath, '/orders');
      } else assert.equal(f.probe.current.busy, '');
    } finally { await f.h.close(); }
  });
  for (const outcome of ['success', 'error']) test(`${name} late ${outcome} after PDF retirement cannot adopt checks/status/revision/navigation`, async () => {
    const f = await setup(), pending = deferred(); let operation;
    try {
      f.t.on(method, BASE + suffix, () => pending.promise);
      operation = await start(f.h, () => invoke(f.probe.current));
      assert.equal(calls(f, method, BASE + suffix).length, 1);
      await retire(f, 'pdf'); const before = snapshot(f), reads = calls(f, 'get', BASE).length;
      await settleOld(f, pending, operation, outcome, { data: { workflow: { ...f.workflow(), revision: 99 },
        pre_save_checks: {}, pre_save_status: {}, anomaly_review: { warnings: [] } } });
      unchanged(f, before); assert.equal(calls(f, 'get', BASE).length, reads);
    } finally { pending.resolve({ data: {} }); if (operation) await operation.promise; await f.h.close(); }
  });
}

const settings = [
  ['columns', '/facility-template-columns', p => p.saveFacilityTemplateColumns()],
  ['copy', '/expanded-cell-copy-mode', p => p.updateExpandedCellCopyMode('disabled')],
];
for (const boundary of ['route', 'auth', 'input', 'operation']) for (const outcome of ['success', 'error'])
test(`finalConfirm late ${outcome} after ${boundary} cannot navigate or adopt confirmation`, async () => {
  const f = await setup(), pending = deferred(); let operation;
  try {
    f.t.on('post', `${BASE}/confirm`, () => pending.promise);
    operation = await start(f.h, () => f.probe.current.finalConfirm());
    assert.equal(calls(f, 'post', `${BASE}/confirm`).length, 1);
    await retire(f, boundary); const before = snapshot(f);
    await settleOld(f, pending, operation, outcome, { data: { workflow: {
      ...f.workflow(), state: 'confirmed', revision: 99,
    } } });
    unchanged(f, before);
    assert.equal(f.h.nav.router.asPath, `/orders/${ORDER}/workflow-v2`);
  } finally { pending.resolve({ data: {} }); if (operation) await operation.promise; await f.h.close(); }
});
for (const [name, suffix, invoke] of settings) {
  test(`${name} normal own revision/discard/refresh does not retire itself`, async () => {
    const f = await setup();
    try {
      await f.h.settle(() => invoke(f.probe.current));
      const [request] = calls(f, 'put', BASE + suffix); assert.ok(request);
      assert.equal(request.config.headers['If-Match'], '"7"');
      assert.equal(f.probe.current.workflow.revision, 8); assert.equal(f.probe.current.sheetPayload, null);
      if (name === 'columns') {
        assert.equal(request.body.columns.length, fields.length);
        assert.match(f.probe.current.facilityTemplateMessage, /保存しました/);
        assert.equal(f.probe.current.facilityTemplateSaving, false);
      } else {
        assert.deepEqual(clone(request.body), { mode: 'disabled' });
        assert.equal(f.probe.current.expandedCellCopyMode, 'disabled');
        assert.match(f.probe.current.message, /設定を変更しました/);
        assert.equal(f.probe.current.expandedCellCopySaving, false);
      }
    } finally { await f.h.close(); }
  });
  for (const background of ['selected', 'revision']) for (const outcome of ['success', 'error'])
  test(`${name} late ${outcome} cannot internally adopt after background ${background} refresh`, async () => {
    const f = await setup(), pending = deferred(); let operation;
    try {
      f.t.on('put', BASE + suffix, () => pending.promise);
      operation = await start(f.h, () => invoke(f.probe.current));
      assert.equal(calls(f, 'put', BASE + suffix).length, 1);
      f.state.workflow.revision = 20;
      if (background === 'selected') f.state.workflow.selected_ocr_result_id = NEXT;
      await f.h.settle(() => f.probe.current.refreshAll());
      assert.equal(f.probe.current.workflow.revision, 20);
      await feedback(f); const before = snapshot(f);
      const columnDraft = f.probe.current.facilityTemplateColumnDraft;
      const mode = f.probe.current.expandedCellCopyMode;
      await settleOld(f, pending, operation, outcome, { data: { workflow: { ...f.workflow(), revision: 21 },
        resolved_config: clone(resolvedConfig), expanded_cell_copy_mode: 'disabled', selected_ocr_result_id: SELECTED } });
      unchanged(f, before);
      assert.equal(f.probe.current.facilityTemplateColumnDraft, columnDraft);
      assert.equal(f.probe.current.expandedCellCopyMode, mode);
    } finally { pending.resolve({ data: {} }); if (operation) await operation.promise; await f.h.close(); }
  });
}

// Control ONLY the production poll delays. The real scheduled async callback is
// retained; React/helper timers, intervals and all handler/ownership code remain real.
function pollClock(h) {
  const win = h.document.defaultView, descriptors = new Map(), queue = new Map(); let next = 1000000;
  const timeout = win.setTimeout.bind(win), clear = win.clearTimeout.bind(win);
  for (const name of ['setTimeout', 'clearTimeout']) descriptors.set(name, Object.getOwnPropertyDescriptor(win, name));
  Object.defineProperty(win, 'setTimeout', { configurable: true, writable: true, value(fn, delay, ...args) {
    if (delay !== 1200 && delay !== 3000) return timeout(fn, delay, ...args);
    const id = next++; queue.set(id, { fn, delay, args }); return id;
  } });
  Object.defineProperty(win, 'clearTimeout', { configurable: true, writable: true, value(id) {
    if (!queue.delete(id)) clear(id);
  } });
  return { queue,
    fire() { const [id, timer] = queue.entries().next().value || []; assert.ok(timer, 'actual poll scheduled');
      queue.delete(id); return timer.fn(...timer.args); },
    restore() { queue.clear(); for (const [name, descriptor] of descriptors) {
      if (descriptor) Object.defineProperty(win, name, descriptor); else delete win[name];
    } },
  };
}
const jobReply = (revision = 9, overrides = {}) => ({ data: { job: {
  job_id: JOB, order_id: ORDER, status: 'done', workflow_completion_revision: 8,
  workflow_result_revision: revision, ...overrides,
}, result: { status: 'ok', patches: [{ row_index: 0, col_index: 4,
  current_value: '2', suggested_value: '7' }], llm: { status: 'ok' } } } });
async function startJob(f, clock, dirty = false) {
  if (dirty) await f.h.change(f.h.document.querySelector('[data-sheet-row="0"][data-sheet-col="4"]'), '7');
  await f.h.settle(() => f.probe.current.proposeSheetAutoEdit());
  assert.equal(calls(f, 'post', `${BASE}/sheet/auto-edit`).length, 1);
  assert.equal(f.probe.current.busy, '', 'intentional runAction busy clearance completed');
  assert.equal(f.probe.current.workflow.revision, 8);
  assert.equal(f.probe.current.editorVersion('sheet').baseRevision, dirty ? 8 : null);
  assert.equal(clock.queue.size, 1); assert.equal([...clock.queue.values()][0].delay, 1200);
}
for (const dirty of [false, true]) test(`AI ${dirty ? 'dirty' : 'clean'} start survives own helper completion and busy clearance`, async () => {
  const f = await setup(), clock = pollClock(f.h);
  try {
    f.t.on('get', `${BASE}/sheet/auto-edit/${JOB}`, () => jobReply());
    await startJob(f, clock, dirty);
    const beforeRows = clone(f.probe.current.sheetPayload.rows);
    await f.h.settle(() => clock.fire());
    assert.equal(calls(f, 'get', `${BASE}/sheet/auto-edit/${JOB}`).length, 1);
    assert.equal(f.probe.current.workflowRevisionRef.current.revision, 9);
    assert.equal(f.probe.current.sheetAutoEditResult.patches[0].suggested_value, '7');
    assert.deepEqual(clone(f.probe.current.sheetPayload.rows), beforeRows, 'candidate is not silently applied');
    assert.match(f.h.document.body.textContent, /AI自動編集の候補を作成しました/);
    assert.equal(clock.queue.size, 0);
  } finally { clock.restore(); await f.h.close(); }
});
for (const boundary of ['route', 'auth', 'session', 'pdf', 'input', 'selected', 'operation'])
for (const stage of ['timer', 'retry', 'success', 'error']) test(`AI ${stage} after ${boundary} retirement cannot request/adopt/retry/clobber`, async () => {
  const f = await setup(), clock = pollClock(f.h), pending = deferred(); let operation;
  try {
    f.t.on('get', `${BASE}/sheet/auto-edit/${JOB}`, () => pending.promise);
    await startJob(f, clock);
    if (stage === 'retry') {
      f.t.on('get', `${BASE}/sheet/auto-edit/${JOB}`, () => Promise.reject(new Error('retryable synthetic failure')));
      await f.h.settle(() => clock.fire());
      assert.equal(calls(f, 'get', `${BASE}/sheet/auto-edit/${JOB}`).length, 1);
      assert.equal([...clock.queue.values()][0].delay, 3000);
    } else if (stage !== 'timer') {
      operation = await start(f.h, () => clock.fire());
      assert.equal(calls(f, 'get', `${BASE}/sheet/auto-edit/${JOB}`).length, 1);
    }
    if (boundary === 'operation') {
      // Another page action retires the old candidate without joining its held status read.
      await f.h.settle(() => f.probe.current.runAction('別の操作', async () => {}, {refreshAfter: false}));
      await feedback(f);
    } else await retire(f, boundary);
    const before = snapshot(f);
    if (stage === 'timer' || stage === 'retry') await f.h.settle(() => clock.fire());
    else await settleOld(f, pending, operation, stage, jobReply());
    unchanged(f, before); assert.equal(clock.queue.size, 0, 'no retired retry');
    assert.equal(calls(f, 'get', `${BASE}/sheet/auto-edit/${JOB}`).length, stage === 'timer' ? 0 : 1);
  } finally { pending.resolve(jobReply()); if (operation) await operation.promise; clock.restore(); await f.h.close(); }
});
for (const invalid of ['foreign-job', 'missing-job', 'diagnostic', 'unsafe-diagnostic', 'older-revision'])
test(`AI ${invalid} stops visibly without revision regression or retry or unsafe diagnostics`, async () => {
  const f = await setup(), clock = pollClock(f.h);
  const secret = 'SECRET_INTERNAL_TRACE_CREDENTIAL';
  try {
    const response = jobReply(invalid === 'older-revision' ? 7 : 9);
    if (invalid === 'foreign-job') response.data.job.job_id = 'foreign-job';
    if (invalid === 'missing-job') delete response.data.job;
    if (invalid === 'diagnostic' || invalid === 'unsafe-diagnostic') {
      response.data.diagnostic = { error: invalid === 'diagnostic' ? 'workflow_revision_conflict' : secret };
      delete response.data.result;
    }
    f.t.on('get', `${BASE}/sheet/auto-edit/${JOB}`, () => response);
    await startJob(f, clock);
    const raw = clone(f.probe.current.sheetPayload.rows);
    await f.h.settle(() => clock.fire());
    assert.equal(f.probe.current.workflowRevisionRef.current.revision, 8);
    assert.equal(f.probe.current.sheetAutoEditJobInputRef.current, null);
    assert.deepEqual(clone(f.probe.current.sheetPayload.rows), raw);
    assert.ok(f.probe.current.error); assert.ok(f.h.document.body.textContent.includes(f.probe.current.error));
    assert.ok(!f.probe.current.error.includes(secret)); assert.ok(!f.h.document.body.textContent.includes(secret));
    assert.equal(clock.queue.size, 0); assert.equal(calls(f, 'get', `${BASE}/sheet/auto-edit/${JOB}`).length, 1);
  } finally { clock.restore(); await f.h.close(); }
});
test('AI current transport failure retains original three retry limit and readable error', async () => {
  const f = await setup(), clock = pollClock(f.h);
  try {
    f.t.on('get', `${BASE}/sheet/auto-edit/${JOB}`, () => Promise.reject(new Error('synthetic poll unavailable')));
    await startJob(f, clock);
    for (let index = 0; index < 4; index++) {
      await f.h.settle(() => clock.fire());
      assert.equal(calls(f, 'get', `${BASE}/sheet/auto-edit/${JOB}`).length, index + 1);
      assert.equal(clock.queue.size, index < 3 ? 1 : 0);
      if (index < 3) assert.equal([...clock.queue.values()][0].delay, 3000);
    }
    assert.equal(f.probe.current.sheetAutoEditResult.status, 'failed');
    assert.ok(f.probe.current.error); assert.equal(f.probe.current.workflowRevisionRef.current.revision, 8);
  } finally { clock.restore(); await f.h.close(); }
});

for (const boundary of ['route', 'auth', 'input', 'selected', 'operation'])
for (const outcome of ['success', 'error']) test(`AI initial POST late ${outcome} after ${boundary} cannot adopt or start polling`, async () => {
  const f = await setup(), clock = pollClock(f.h), pending = deferred(); let operation;
  const response = { data: { workflow: { ...f.workflow(), revision: 8 }, job: {
    job_id: JOB, order_id: ORDER, status: 'running', workflow_completion_revision: 8,
  } } };
  try {
    f.t.on('post', `${BASE}/sheet/auto-edit`, () => pending.promise);
    operation = await start(f.h, () => f.probe.current.proposeSheetAutoEdit());
    const requests = calls(f, 'post', `${BASE}/sheet/auto-edit`);
    assert.equal(requests.length, 1);
    assert.equal(requests[0].config.headers['If-Match'], '"7"');
    assert.deepEqual(clone(requests[0].body.sheet.rows), clone(f.state.saved.rows));
    assert.equal(clock.queue.size, 0, 'POST still pending, polling has not begun');
    await retire(f, boundary);
    const before = snapshot(f), beforeJob = f.probe.current.sheetAutoEditJobInputRef.current;
    assert.equal(beforeJob, null, 'no job was adopted before initial POST completion');
    await settleOld(f, pending, operation, outcome, response);
    unchanged(f, before);
    assert.equal(f.probe.current.sheetAutoEditJobInputRef.current, beforeJob);
    assert.equal(clock.queue.size, 0, 'retired POST cannot schedule a poll');
    assert.equal(calls(f, 'get', `${BASE}/sheet/auto-edit/${JOB}`).length, 0);
    if (boundary === 'input') assert.equal(f.probe.current.pendingSheetCellEditsRef.current.get('0:4').value, '19');
  } finally { pending.resolve(response); if (operation) await operation.promise; clock.restore(); await f.h.close(); }
});

for (const stage of ['refresh', 'load']) test(`facility save ${stage} failure is visible and cannot publish successful completion`, async () => {
  const f = await setup(), failure = `synthetic follow-up ${stage} failure`;
  const path = stage === 'refresh' ? `${BASE}/display?scope=summary&selected_document_id=${PDF}` : `${BASE}/facility-config`;
  const raw = f.probe.current.sheetPayload, beforeRows = clone(raw.rows);
  try {
    const priorReads = calls(f, 'get', path).length;
    f.t.on('get', path, () => Promise.reject(new Error(failure)));
    await f.h.settle(() => f.probe.current.saveFacilityTemplateColumns());
    const requests = calls(f, 'put', `${BASE}/facility-template-columns`);
    assert.equal(requests.length, 1);
    assert.equal(requests[0].config.headers['If-Match'], '"7"');
    assert.equal(f.probe.current.workflowRevisionRef.current.revision, 8, 'own command adopted before follow-up failure');
    assert.ok(calls(f, 'get', path).length > priorReads, 'failure is in the actual follow-up read');
    assert.equal(f.probe.current.facilityTemplateSaving, false);
    assert.ok(!f.probe.current.facilityTemplateMessage.includes('施設区分列を保存しました'));
    assert.ok(!f.h.document.body.textContent.includes('施設区分列を保存しました'));
    assert.ok(f.h.document.body.textContent.includes(failure), 'read failure remains visible in the actual UI');
    assert.deepEqual(clone(raw.rows), beforeRows, 'discard does not mutate original operator rows');
  } finally { await f.h.close(); }
});

for (const stage of ['refresh', 'load'])
for (const boundary of ['route', 'auth'])
for (const outcome of ['success', 'error']) test(`facility save ${stage} late ${outcome} after ${boundary} cannot publish completion`, async () => {
  const f = await setup(), pending = deferred(); let operation;
  const path = stage === 'refresh' ? `${BASE}/display?scope=summary&selected_document_id=${PDF}` : `${BASE}/facility-config`;
  try {
    const priorReads = calls(f, 'get', path).length;
    f.t.on('get', path, () => pending.promise);
    operation = await start(f.h, () => f.probe.current.saveFacilityTemplateColumns());
    await f.h.waitFor(() => calls(f, 'get', path).length > priorReads, 'own save reached pending follow-up read');
    const requests = calls(f, 'put', `${BASE}/facility-template-columns`);
    assert.equal(requests.length, 1);
    assert.equal(requests[0].config.headers['If-Match'], '"7"');
    assert.equal(f.probe.current.workflowRevisionRef.current.revision, 8);
    assert.equal(f.probe.current.sheetPayload, null, 'normal own save intentionally discarded sheet');
    assert.ok(!f.probe.current.facilityTemplateMessage.includes('施設区分列を保存しました'));
    const response = stage === 'refresh' ? { data: {workflow: f.workflow(), ocr_candidates: require('./helpers/ocr-candidates.cjs')(ORDER, [], f.workflow())} }
      : { data: facilityConfig(f.workflow()) };
    await retire(f, boundary);
    const before = snapshot(f), beforeMessage = f.probe.current.facilityTemplateMessage;
    const beforeColumns = f.probe.current.facilityTemplateColumnDraft;
    const templateReads = calls(f, 'get', `${BASE}/facility-config`).length;
    await settleOld(f, pending, operation, outcome, response);
    unchanged(f, before);
    assert.equal(f.probe.current.facilityTemplateMessage, beforeMessage);
    assert.equal(f.probe.current.facilityTemplateColumnDraft, beforeColumns);
    assert.ok(!f.h.document.body.textContent.includes('施設区分列を保存しました'));
    assert.equal(calls(f, 'get', `${BASE}/facility-config`).length, templateReads,
      'retired follow-up cannot start another template read');
  } finally { pending.resolve({ data: stage === 'refresh' ? f.workflow() : facilityConfig(f.workflow()) });
    if (operation) await operation.promise; await f.h.close(); }
});

// Synthetic transport/mounted production UI only; backend receipt validation is
// covered separately by the owned SQLite/service/HTTP definitions, not mocked here.
for (const [code, label] of [
  ['selected_pdf_document_required', '注文に紐づくFAX PDFを確認してください。'],
  ['selected_pdf_input_mismatch', '選択したFAX PDFが注文の参照元と一致していません。'],
  ['selected_pdf_digest_required', 'FAX PDFの照合情報が不足しているため、処理を停止しています。'],
  ['selected_pdf_generation_required', 'FAX PDFの保存版を特定できないため、処理を停止しています。'],
  ['menu_amount_unresolved', '月次メニューの一人量または単位を確認してください。月次メニューで対象献立の「1人前数量」と「単位」を修正し、献立の対応が不明な場合はメニュールールを確認してください。未登録の付け合わせは「メニューマスター」の「新規追加」で添え名を入力し、「単位」と「1人前数量」を登録してください。設定を保存したら注文を開き直し、「出力確認を作成」を押してください。'],
]) test(`readonly ${code} keeps exact message, blocks both output callbacks and preserves raw cells`, async () => {
  const f = await setup();
  try {
    f.state.saved = sheet(RAW);
    f.state.workflow.menu_amount_resolution = { status: 'unresolved', blocker: code,
      message: code, affected_lines: [] };
    await f.h.settle(() => f.probe.current.refreshAll());
    await f.h.settle(() => f.probe.current.setVisibleStep(4));
    assert.equal(f.probe.current.workflow.menu_amount_resolution.blocker, code);
    const original = clone(f.probe.current.sheetPayload.rows);
    assert.deepEqual(original[0].slice(4), CLEAN);
    assert.ok(f.h.document.body.textContent.includes(label));
    if (code !== 'menu_amount_unresolved') {
      assert.ok(!f.h.document.body.textContent.includes('月次メニューの一人量または単位を確認してください'));
    }
    for (const text of ['出力確認を作成', '確定して一覧にもどる']) {
      const button = [...f.h.document.querySelectorAll('button')].find(item => item.textContent.trim() === text);
      assert.ok(button, text);
      assert.equal(button.disabled, true, text);
    }
    for (const action of ['runBagging', 'finalConfirm']) {
      await f.h.settle(() => f.probe.current[action]());
      assert.equal(f.probe.current.error, label);
      assert.ok(f.h.document.body.textContent.includes(label));
      assert.deepEqual(clone(f.probe.current.sheetPayload.rows), original);
      assert.equal(calls(f, 'post', `${BASE}/bagging`).length, 0);
      assert.equal(calls(f, 'post', `${BASE}/confirm`).length, 0);
      assert.equal(f.h.nav.router.asPath, `/orders/${ORDER}/workflow-v2`);
    }
    assert.deepEqual(clone(f.state.saved.rows[0].slice(4)), RAW);
  } finally { await f.h.close(); }
});

for (const action of ['runBagging', 'finalConfirm'])
test(`resolved receipt boundary retains ordinary ${action} output and raw cells`, async () => {
  const f = await setup();
  try {
    f.state.saved = sheet(NUMERIC);
    await f.h.settle(() => f.probe.current.refreshAll());
    await f.h.settle(() => f.probe.current.setVisibleStep(4));
    const original = clone(f.probe.current.sheetPayload.rows);
    assert.deepEqual(original[0].slice(4), NUMERIC);
    for (const text of ['出力確認を作成', '確定して一覧にもどる']) {
      const button = [...f.h.document.querySelectorAll('button')].find(item => item.textContent.trim() === text);
      assert.ok(button, text);
      assert.equal(button.disabled, false, text);
    }
    assert.ok(!f.h.document.body.textContent.includes('月次メニューの一人量または単位を確認してください'));
    await f.h.settle(() => f.probe.current[action]());
    const path = action === 'runBagging' ? 'bagging' : 'confirm';
    const requests = calls(f, 'post', `${BASE}/${path}`);
    assert.equal(requests.length, 1);
    assert.equal(requests[0].config.headers['If-Match'], '"7"');
    assert.equal(f.probe.current.error, '');
    assert.deepEqual(clone(f.state.saved.rows), original);
    if (action === 'runBagging') assert.deepEqual(clone(f.probe.current.sheetPayload.rows), original);
    else assert.equal(f.h.nav.router.asPath, '/orders');
  } finally { await f.h.close(); }
});

test('completed Gemini fax advances to editable review once, without saving', async () => {
  const f = fixture(), probe = probeFor();
  f.state.saved = null;
  Object.assign(f.state.workflow, {state:'ocr_completed', navigation:{step:2,scope:'ocr'},
    selected_ocr_result_id:null, saved_sheet_id:null, output_bundle_id:null, completed_fax_result_id:SELECTED,
    ocr_job:{ocr_job_id:JOB, status:'done', selected_document_id:PDF}});
  const path = `${BASE}/ocr-results/${SELECTED}/select`;
  f.t.on('post', path, () => f.command({state:'ocr_selected', selected_ocr_result_id:SELECTED,
    completed_fax_result_id:null, navigation:{step:3,scope:'sheet'}}));
  const h = await mount('src/pages/orders/[id]/workflow-v2.tsx', {
    api:f.t.api, probe, route:`/orders/${ORDER}/workflow-v2`});
  try {
    await h.waitFor(() => probe.current?.sheetPayload && !probe.current.busy, 'automatic review');
    assert.equal(calls(f,'post',path).length,1);
    assert.equal(calls(f,'post',`${BASE}/sheet-source`).length,1);
    assert.equal(calls(f,'put',`${BASE}/sheet`).length,0);
    assert.equal(probe.current.visibleStep,3);
  } finally { await h.close(); }
});

for (const mode of ['saved', 'missing', 'old', 'other-document']) {
  test('FAX header review replaces the generic failure in the status panel: ' + mode, async () => {
    const f = fixture(), probe = probeFor();
    f.state.saved = null;
    const proposal = {facility_id:'facility-A', facility_matches:true, registered_facility:'確認用施設',
      printed_facility:'確認用施設', digest:'proposal', roles:['quantity','quantity'],
      registered:[['常食'],['禁食','ゴマアレルギー']], observed:[['常食'],['禁食','その他']],
      source:mode === 'old' ? undefined : 'bound'};
    Object.assign(f.state.workflow, {state:'ocr_failed',navigation:{step:1,scope:'summary'},
      blockers:['fax_template_review_required'],headline:'OCR停止: fax_template_review_required',
      selected_ocr_result_id:null,saved_sheet_id:null,output_bundle_id:null,
      ocr_job:{status:'failed',ocr_job_id:'job',workflow_attempt_id:'attempt',
        selected_document_id:mode === 'other-document' ? 'pdf-B' : PDF,
        error:'fax_template_review_required',fax_template_proposal:mode === 'missing' ? null : proposal}});
    const h = await mount('src/pages/orders/[id]/workflow-v2.tsx', {
      api:f.t.api,probe,route:`/orders/${ORDER}/workflow-v2`});
    try {
      await h.waitFor(() => probe.current?.workflow?.revision === 7 && probe.current.effectiveSelectedDocumentId === PDF);
      const panel = h.document.querySelector('.state-panel');
      assert.match(panel.textContent,/FAXの見出し変更の確認待ち/);
      assert.doesNotMatch(h.document.body.textContent,/OCR失敗:|fax_template_review_required/);
      if (mode === 'missing') assert.match(panel.textContent,/変更案を再取得|取得中/);
      else {
        assert.match(panel.textContent,/ゴマアレルギー.*→.*その他/);
        if (mode === 'old') assert.match(panel.textContent,/数量が保存されていません/);
        else assert.equal(h.button('見出しの変更を承認して続行').disabled,mode === 'other-document');
      }
      assert.equal(f.t.calls.filter(c => c.method === 'post').length,0);
    } finally {await h.close();}
  });
}

test('work guidance keeps technical history and bulk controls closed while exposing the next check', async () => {
  const f = await setup();
  try {
    const doc = f.h.document;
    const closed = el => Boolean(el.closest('details:not([open])'));
    assert.ok(closed(doc.querySelector('.lineage-summary')));
    assert.ok(closed(doc.querySelector('.summary-grid--order-info')));
    assert.ok(closed(f.h.button('列全体へ入力')));
    assert.ok(closed(f.h.button('AI自動補正を提案')));
    const main = doc.querySelector('.task-primary button');
    assert.ok(main && !closed(main));
    assert.match(main.textContent,/異常チェック|確認して保存/);
    assert.equal(doc.querySelectorAll('.step-nav [aria-current=step]').length,1);
    assert.ok(!closed(doc.querySelector('.sheet-table')));
    await f.h.settle(() => f.probe.current.setVisibleStep(1));
    assert.ok(closed(f.h.button('OCR選択を解除')));
    assert.ok(!closed(doc.querySelector('.next-task h2')));
    assert.equal(f.t.calls.filter(call => call.method === 'post').length,0);
  } finally {await f.h.close();}
});
