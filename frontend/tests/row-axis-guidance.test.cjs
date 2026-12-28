const test = require('node:test');
const assert = require('node:assert/strict');
const path = require('node:path');
const React = require('react');
const { renderToStaticMarkup } = require('react-dom/server');
const { sourceLoader } = require('./helpers/modernization-source-loader.cjs');

test('row review identifies the missing date, mismatched band and header check', async t => {
  const loader = sourceLoader(path.resolve(__dirname, '..'), { requirePackage: require, shared: new Map() }, { imports: new Map() });
  t.after(() => loader.close());
  const { RowAxisPanel } = loader.load('src/features/order-workflow/components/RowAxisPanel.tsx');
  const render = (boundaries, loading = false) => renderToStaticMarkup(React.createElement(RowAxisPanel, {
    rowAxisYs: [0, 10, 20, 30, 40], rowDayBoundaries: boundaries, rowAxisLoading: loading,
    rowAxisReview: { header_band_count: 2, error_detail: 'fax_body_header_boundary_unresolved',
      calendar_days: [{date: '2027-01-03', expected_band_count: 1}, {date: '2027-01-04', expected_band_count: 1}] },
  }));
  assert.match(render(['0', '', '2']), /2027-01-04 の最初の行/);
  assert.match(render(['0', '2', '2']), /2027-01-03 の献立は1行/);
  assert.match(render(['0', '1', '2']), /STEP1.6で数量欄の縦線/);
  assert.doesNotMatch(render([], true), /現在 5 本/);
});

test('conflicting column counts expose the facility and week check', async t => {
  const loader = sourceLoader(path.resolve(__dirname, '..'), { requirePackage: require, shared: new Map() }, { imports: new Map() });
  t.after(() => loader.close());
  const { HeaderAxisPanel } = loader.load('src/features/order-workflow/components/HeaderAxisPanel.tsx');
  const render = error_detail => renderToStaticMarkup(React.createElement(HeaderAxisPanel, {
    headerAxisReview: { error_detail }, headerAxisXs: [], headerAxisTimeoutSeconds: 180,
  }));
  assert.match(render('header_x_cluster_count_mismatch'), /STEP1で原本の施設名/);
  assert.doesNotMatch(render(null), /STEP1で原本の施設名/);
});
