const fs = require('fs'), path = require('path'), ts = require('typescript');
const { execFileSync } = require('node:child_process');
process.chdir(path.resolve(__dirname, '../..'));
const baseline = '0b2e7d75bdc3e64994cbe40732514e234b864e78';
const base = 'frontend/src/features/order-workflow', page = 'frontend/src/pages/orders/[id]/workflow-v2.tsx';
function files(dir) { return fs.readdirSync(dir, { withFileTypes: true }).flatMap(x => x.isDirectory() ? files(path.join(dir, x.name)) : /\.tsx?$/.test(x.name) ? [path.join(dir, x.name)] : []); }
const paths = [page, ...files(base)], asts = new Map(paths.map(f => [f, ts.createSourceFile(f, fs.readFileSync(f, 'utf8'), 99, true, f.endsWith('.tsx') ? 4 : 3)]));
let errors = [];
const graph = new Map;
for (const [f, sf] of asts) {
    for (const e of sf.parseDiagnostics)
        errors.push({ file: f, parse: ts.flattenDiagnosticMessageText(e.messageText, ' '), line: sf.getLineAndCharacterOfPosition(e.start).line + 1 });
    const deps = [];
    for (const st of sf.statements) {
        if (!ts.isImportDeclaration(st))
            continue;
        const spec = st.moduleSpecifier.text;
        if (spec.startsWith('.')) {
            let target = path.normalize(path.join(path.dirname(f), spec));
            target = [target + '.ts', target + '.tsx', target + '/index.ts', target + '/index.tsx'].find(p => fs.existsSync(p));
            if (!target)
                errors.push({ file: f, missing: spec });
            else if (asts.has(target))
                deps.push(target);
        }
        else if (!['react', 'next/router', 'next/link', '@mui/material', '@mui/material/styles', '@sawa/ui'].includes(spec))
            errors.push({ file: f, nonRelative: spec });
    }
    graph.set(f, deps);
}
const visiting = new Set, visited = new Set;
function walk(f) { if (visiting.has(f)) {
    errors.push({ cycle: f });
    return;
} if (visited.has(f))
    return; visiting.add(f); for (const d of graph.get(f) || [])
    walk(d); visiting.delete(f); visited.add(f); }
paths.forEach(walk);
const sf = asts.get(page), fn = sf.statements.find(ts.isFunctionDeclaration), ret = fn.body.statements.filter(ts.isReturnStatement).at(-1);
let probes = [];
for (const st of fn.body.statements) {
    if (st.getStart(sf) > ret.getStart(sf))
        continue;
    if (ts.isVariableStatement(st))
        for (const d of st.declarationList.declarations)
            if (ts.isObjectBindingPattern(d.name) && d.initializer?.getText(sf) === 'controller')
                probes = d.name.elements.map(e => e.name.getText(sf));
}
const expectedProbes = `acceptRecognitionReview adoptReadWorkflow applyAnomalyCorrections applySheetAutoEditPatches applySingleAnomalyCorrection applySingleSheetAutoEditPatch applyVisibleOcrSuggestions applyWeekValue beginWorkflowEditorEdit busy capturePageOwner commonJobStatus confirmContext contextFacilityResolution contextForm deleteOcr dismissSingleAnomalyWarning downloadMessage editorVersion effectiveSelectedDocumentId error expandedCellCopyMode expandedCellCopySaving facilityTemplateColumnDraft facilityTemplateMessage facilityTemplateSaving fillQuantityColumn finalConfirm flushPendingSheetCellEdits generateSheetFromSelectedOcr getSheetPayloadForAction hasUnsavedWorkflowInput headerAxisLoading headerAxisMessage headerAxisReview headerAxisXs inspection loadAxisReview loadOcrResultDetail loadOutputPreview loadQuadReview loadRawInspection loadRecognitionReview localAnomalyReview manualQuadPoints markSheetDirty message navigation ocrResults openHtmlOutput openOutput orderId outputPreviewLoading outputPreviewMessage ownsPageInput pendingSheetCellEditsRef preSaveChecks preSaveStatus proposeSheetAutoEdit quadReview quadReviewLoading quadReviewMessage rawInspection recognitionDisplayCells recognitionReview recognitionReviewReason recognitionValues refreshAll rowAxisLoading rowAxisMessage rowAxisReview rowAxisYs rowDayBoundaries runAction runAnomalyReview runBagging runOcr saveAxisAndRerun saveFacilityTemplateColumns saveQuadAndRerun saveRecognitionReview saveSheet selectOcr setBusy setColumnFillTarget setColumnFillValue setError setHeaderAxisXs setManualQuadPoints setMessage setRecognitionValues setRowAxisYs setSelectedDocumentId setSwapLeftColumn setSwapRightColumn setVisibleStep sheetAutoEditJobInputRef sheetAutoEditResult sheetDirty sheetDirtyRef sheetEditGenerationRef sheetJson sheetPayload sheetPayloadRef showSheetReview swapQuantityColumns updateExpandedCellCopyMode updateSheetCell visibleStep workflow workflowEditorVersionsRef workflowRevisionRef`.split(' ');
if (JSON.stringify([...probes].sort()) !== JSON.stringify([...expectedProbes].sort()))
    errors.push({ probeNames: false });
if (probes.length !== 112 || new Set(probes).size !== 112)
    errors.push({ probeCount: probes.length });
// AST declaration identity is independent of formatting and the containing module.
const old = ts.createSourceFile('old.tsx', execFileSync('git', ['show', baseline + ':' + page], { encoding: 'utf8' }), 99, true, 4), oldFn = old.statements.find(ts.isFunctionDeclaration), printer = ts.createPrinter();
const oldMethods = new Map;
for (const st of oldFn.body.statements)
    if (ts.isVariableStatement(st))
        for (const d of st.declarationList.declarations)
            if (ts.isIdentifier(d.name) && d.initializer && ts.isArrowFunction(d.initializer))
                oldMethods.set(d.name.text, printer.printNode(ts.EmitHint.Unspecified, d, old));
const found = new Map;
for (const [f, sf] of asts) {
    function visit(n) { if (ts.isVariableDeclaration(n) && ts.isIdentifier(n.name) && oldMethods.has(n.name.text)) {
        const name = n.name.text;
        if (found.has(name))
            errors.push({ ambiguous: name, file: f });
        found.set(name, printer.printNode(ts.EmitHint.Unspecified, n, sf));
    } ts.forEachChild(n, visit); }
    visit(sf);
}
for (const [name, text] of oldMethods) {
    if (found.get(name) !== text)
        errors.push({ changedDeclaration: name });
}
const effects = sf => { const out = []; function visit(n) { if (ts.isCallExpression(n) && n.expression.getText(sf) === 'useEffect')
    out.push(printer.printNode(ts.EmitHint.Unspecified, n, sf)); ts.forEachChild(n, visit); } visit(sf); return out.sort(); };
const oldEffects = effects(old), newEffects = [...asts.values()].flatMap(effects).sort();
if (JSON.stringify(oldEffects) !== JSON.stringify(newEffects))
    errors.push({ effectIdentity: false, old: oldEffects.length, new: newEffects.length });
const pure = old.statements.filter(ts.isVariableStatement).flatMap(st => st.declarationList.declarations);
let preservedPure = 0;
for (const declaration of pure) {
    const name = declaration.name.getText(old);
    let match;
    for (const ast of asts.values())
        for (const statement of ast.statements) {
            if (ts.isVariableStatement(statement))
                for (const candidate of statement.declarationList.declarations) {
                    if (candidate.name.getText(ast) === name)
                        match = printer.printNode(ts.EmitHint.Unspecified, candidate, ast);
                }
        }
    if (match === printer.printNode(ts.EmitHint.Unspecified, declaration, old))
        preservedPure++;
    else
        errors.push({ changedPureDeclaration: name });
}
const sourceTests = ['config/ocr-resource-gate.test.mjs', 'config/saved-workflow-readonly.test.mjs',
    'facility-override-shape.test.cjs', 'fax-orientation-template.test.cjs', 'h2-quad-owner.test.cjs',
    'ocr-recognition-recovery.test.cjs', 'ocr-row-recovery.test.cjs', 'order-facility-read.test.cjs',
    'workflow-controls-source.test.cjs', 'workflow-demand-read-contract.test.cjs'];
function assertionCount(input) {
    const ast = ts.createSourceFile('test.js', input, ts.ScriptTarget.Latest, true, ts.ScriptKind.JS);
    for (const diagnostic of ast.parseDiagnostics)
        errors.push({ testParse: ts.flattenDiagnosticMessageText(diagnostic.messageText, ' ') });
    let count = 0;
    function visit(node) {
        if (ts.isCallExpression(node) && /^assert(?:\.|$)/.test(node.expression.getText(ast)))
            count++;
        ts.forEachChild(node, visit);
    }
    visit(ast);
    return count;
}
for (const file of sourceTests) {
    const name = 'frontend/tests/' + file;
    const before = assertionCount(execFileSync('git', ['show', baseline + ':' + name], { encoding: 'utf8' }));
    const after = assertionCount(fs.readFileSync(name, 'utf8'));
    if (before !== after)
        errors.push({ assertionCount: file, before, after });
}
const summary = { preservedPureDeclarations: preservedPure, sourceTestFiles: sourceTests.length, files: paths.length, probes: probes.length, relativeImports: !errors.some(e => e.missing || e.nonRelative), dag: !errors.some(e => e.cycle), parse: !errors.some(e => e.parse), originalMethods: oldMethods.size, preservedMethods: found.size, originalEffects: oldEffects.length, preservedEffects: newEffects.length, errors };
console.log(JSON.stringify(summary));
process.exitCode = errors.length ? 1 : 0;
