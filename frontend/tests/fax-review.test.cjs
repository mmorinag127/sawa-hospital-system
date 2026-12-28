const test = require('node:test');
const assert = require('node:assert/strict');
const ts = require('typescript');
const fs = require('node:fs');
const code = ts.transpileModule(fs.readFileSync('src/features/order-workflow/hooks/useFaxReview.ts','utf8'),
 {compilerOptions:{module:ts.ModuleKind.CommonJS, target:ts.ScriptTarget.ES2020}}).outputText;
function setup() {
 const ref = {current:new Set()}, mod = {}, calls = [];
 new Function('require','exports',code)(() => ({useRef:()=>ref,useEffect:fn=>fn()}),mod);
 const panel={displayReadyRef:{current:'ocr'},ocrResults:[{ocr_result_id:'old'},{ocr_result_id:'new'}],selectOcr:id=>calls.push(id)};
 const c={workflowInputReady:true,orderId:'A',effectiveSelectedDocumentId:'doc',visibleStep:2,
 workflow:{order_id:'A',revision:2,state:'ocr_completed',completed_fax_result_id:'new',ocr_job:{selected_document_id:'doc'}},
 ocrSelectionPanel:panel,sheetPanel:{generateSheetFromSelectedOcr:()=>calls.push('prepare')}};
 return {c,calls,run:()=>mod.useFaxReview(c)};
}
test('one matching result and one editable projection, even on rerender',()=>{
 const {c,calls,run}=setup();run();run();
 c.visibleStep=3;c.ocrSelectionPanel.displayReadyRef.current='sheet';
 Object.assign(c.workflow,{revision:3,state:'ocr_selected',selected_ocr_result_id:'new'});
 run();run();assert.deepEqual(calls,['new','prepare']);
});
test('no mutation on stale document, history, failed job, saved edits or conflict',()=>{
 for(const patch of [{effectiveSelectedDocumentId:'other'},{sheetDirty:true},{sheetConflict:true},{ocrBindingError:'bad'},{orderId:'B'}]){
 const {c,calls,run}=setup();Object.assign(c,patch);run();assert.deepEqual(calls,[]);}
 for(const patch of [{state:'ocr_failed'},{completed_fax_result_id:'missing'},{saved_sheet_id:'saved'},{ocr_reset:{}}]){
 const {c,calls,run}=setup();Object.assign(c.workflow,patch);run();assert.deepEqual(calls,[]);}
});
