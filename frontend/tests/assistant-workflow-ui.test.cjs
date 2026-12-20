// Actual React screen with a synthetic transport; no Claude/auth/native-business proof.
const test=require('node:test'),assert=require('node:assert/strict'),fs=require('node:fs'),path=require('node:path'),vm=require('node:vm');
const {JSDOM}=require('jsdom'),ts=require('typescript');
const base='/assistant-trial';
const tasks=[
 {id:'hospital_pending_faxes',domain:'hospital',label:'未処理FAXを処理する',description:'未処理を確認して確定します',steps:[]},
 {id:'shift_next_month',domain:'shift',label:'翌月のシフト案を作る',description:'登録条件から作成します',steps:[],month:true,default_month:'2026-11',target_kind:'month'},
 {id:'lunch_daily_bundle',domain:'school-lunch',label:'作業工程表・動線図・実施価格を一括作成する',description:'日次作業をまとめます',steps:[],date:true,target_kind:'menu'},
 {id:'lunch_import',domain:'school-lunch',label:'献立・調理手配書を取り込む',description:'月次の原本を取り込みます',steps:[],month:true,target_kind:'school'}];
for(const [id,domain,label,target_kind,month] of [
 ['hospital_review_faxes','hospital','要確認FAXを確認・訂正する','fax',false],
 ['hospital_outputs','hospital','確定済み注文の帳票を作成する','order',false],
 ['shift_wishes','shift','希望休・勤務条件を反映して作り直す','month',true],
 ['shift_absence','shift','急な欠勤時に組み直す','staff',true],
 ['shift_check','shift','人員不足・勤務制約違反を確認する','candidate',true],
 ['shift_export','shift','確定した勤務表を出力する','confirmed_candidate',true],
 ['lunch_procurement','school-lunch','月間食材必要量・発注案を作る','school',true],
 ['lunch_month_exports','school-lunch','月間帳票をまとめて出力する','school',true],
])tasks.push({id,domain,label,target_kind,month,description:'登録済み対象から提案します',steps:[]});
const config={missing:[],domains:Object.fromEntries(['hospital','shift','school-lunch'].map(k=>[k,{baseline_ready:true}])),budget:{spent_cents:0,reserved_cents:0,monthly_cents:1000,available_cents:1000,notice:'synthetic'}};
const makeRun=(status='waiting_input')=>({id:'r1',task_id:'shift_next_month',instruction:'翌月のシフト案を作る',domains:['shift'],status,spent:0,cap:100,events:[],artifacts:[],conversation:[],task_inputs:{inputs:{month:'2026-11'},targets:[{label:'11月の勤務計画',data:{}}]},pending_question:{id:'q1',role:'assistant',question_id:'question-1',text:'登録内容で作成しますか？',options:['登録内容で進める','確認したい']}});

test('FAX review opens PDF on the left and an editable sheet on the right by default',async()=>{
 const initial={...makeRun('running'),task_id:'hospital_pending_faxes',domains:['hospital'],pending_question:null,
  fax_items:[{fax_id:'F1',state:'awaiting_approval',snapshot:{name:'確認FAX',facility:'施設',week:'2026-11'},
   review:{id:'review1',summary:'数量確認',original:{id:'original1',name:'source.pdf'},
    sheet:{selected_ocr_result_id:'OEV1',fields:['qty.regular'],rows:[['42']]}}}]};
 const h=await mount({initial,beforeGet:async(url,options)=>{
  if(url.endsWith('/faxes/F1/preview/review1'))return {
   data:new Blob(['PNG'],{type:'image/png'}), headers: options?.params?.page ? {'x-fax-page-count':'2'} : {}};
 }});
 try{
  const reads=()=>h.calls.filter(c=>/\/preview\/review1/.test(c.url));
  const layout=h.document.querySelector('.fax-review-layout.with-preview');
  assert.deepEqual([...layout.children].map(child=>child.tagName),['SECTION','FORM']);
  assert.equal(layout.querySelector('form input').value,'42');
  assert.equal(h.button('原本PDF').getAttribute('aria-pressed'),'true');
  assert.deepEqual(reads().map(c=>c.options?.params?.page),[1]);
  assert.match(layout.querySelector('img[alt="FAX原本PDF 1ページ"]').src,/^blob:/);
  const next=h.document.querySelector('[aria-label="次のページ"]');
  await h.click(next);
  assert.match(layout.querySelector('img[alt="FAX原本PDF 2ページ"]').src,/^blob:/);
  await h.click(h.button('OCR重ね表示'));
  assert.ok(layout.querySelector('img[alt="FAX原本PDF 2ページ"]').parentElement.hidden);
  assert.match(layout.querySelector('img[alt="FAXのOCR重ね表示"]').src,/^blob:/);
  await h.click(h.button('原本PDF'));
  assert.equal(layout.querySelector('img[alt="FAX原本PDF 2ページ"]').parentElement.hidden,false);
  assert.deepEqual(reads().map(c=>c.options?.params?.page),[1,2,undefined]);
  assert.equal(h.calls.filter(c=>c.method==='post').length,0);
  await h.click(h.button('原本プレビューを閉じる'));
  assert.equal(h.document.querySelector('.fax-preview'),null);
 }finally{await h.close();}
});

test('administrator reopens saved FAX reviews without using the model resume operation',async()=>{
 const initial={...makeRun('reconciliation_required'),task_id:'hospital_pending_faxes',domains:['hospital'],pending_question:null,
  fax_items:[{fax_id:'F1',state:'awaiting_approval',snapshot:{name:'確認FAX',facility:'施設',week:'2026-11'},
   review:{id:'review1',summary:'数量確認',original:{id:'original1'},sheet:{fields:['qty.regular'],rows:[['42']]}}}]};
 const h=await mount({initial,adminView:true,beforePost:async(url)=>{
  if(url.endsWith('/resume-fax-review')){
   h.setRun({...initial,status:'running',task_inputs:{business_workflow:{fax_review_only:true}}});
   return {data:h.run};
  }
 }});
 try{
  assert.ok(!h.document.body.textContent.includes('保存済みの結果を確認して再開'));
  await h.click(h.button('追加AIなしで確認案を開く'));
  assert.deepEqual(h.calls.filter(call=>call.method==='post').map(call=>call.url),['/assistant-trial/runs/r1/resume-fax-review']);
  assert.equal(h.document.querySelector('input[name="cell-0-0"]').value,'42');
  assert.ok(!h.document.body.textContent.includes('訂正を依頼する'));
 }finally{await h.close();}
});

test('operator can continue approved work on the same budget-paused run', async()=>{
 const initial={...makeRun('budget_reached'), pending_question:null,
  business:{state:'budget_paused',title:'依頼のAI利用上限に達しました',message:'承認の記録を保存しました。',next_action:'reconcile'}};
 const h=await mount({initial,beforePost:async(url)=>{
  if(url.endsWith('/reconcile-business'))return {data:initial};
 }});
 try{
  await h.click(h.button('承認済みの作業を続ける'));
  assert.deepEqual(h.calls.filter(call=>call.method==='post').map(call=>call.url),['/assistant-trial/runs/r1/reconcile-business']);
  assert.ok(h.document.body.textContent.includes('承認の記録を保存しました'));
 }finally{await h.close();}
});

for(const completed of [false,true])test(`owner invoice correction submits reviewed columns and displayed upgrade once without changing budget; completed=${completed}`,async()=>{
 const upgrade={previous_sha256:'a'.repeat(64),current_sha256:'b'.repeat(64),previous_sources:{hospital:{source_revision:'a'.repeat(40)}},current_sources:{hospital:{source_revision:'b'.repeat(40)}}};
 const initial={...makeRun(completed?'completed':'reconciliation_required'),generation:14,task_id:'hospital_pending_faxes',domains:['hospital'],pending_question:null,native_upgrade:upgrade};
 const review={source_sha256:'c'.repeat(64),source_columns:[{source_index:4,header:'Regular',diet_type:'regular',area_id:'X'}],excluded_source_columns:[],invoice_columns:[{name:'Regular',source:'quantity',diet_type:'regular',area_id:'X'}]};
 const h=await mount({initial,adminView:true,beforePost:async(url,body)=>{
  if(url.endsWith('/trial-invoice-columns')){h.setRun({...initial,native_upgrade:null,trial_invoice_columns:body});return {data:h.run};}
 }});
 try{
  if(completed)await h.click(h.document.querySelector('.history-row'));
  const form=[...h.document.querySelectorAll('form')].find(item=>item.textContent.includes('保存済み注文の納品書列訂正'));
  assert.ok(form);
  assert.equal(h.calls.filter(call=>call.url.endsWith('/trial-invoice-columns')).length,0);
  const inputs=form.querySelectorAll('input');
  await h.change(inputs[0],'OA');
  await h.change(form.querySelector('textarea'),JSON.stringify(review));
  await h.change(inputs[1],'Original and saved sheet reviewed; no aggregation');
  if(completed)assert.equal([...h.document.querySelectorAll('button')].some(button=>button.textContent==='修正版へ引き継いで再開'),false);
  await h.click(h.button(completed?'修正版で納品書だけ再出力':'修正版で納品書列を訂正して再開'));
  const requests=h.calls.filter(call=>call.url.endsWith('/trial-invoice-columns'));
  assert.equal(requests.length,1);
  assert.deepEqual(requests[0].body,{...review,order_id:'OA',reason:'Original and saved sheet reviewed; no aggregation',native_upgrade:{generation:14,previous_sha256:upgrade.previous_sha256,current_sha256:upgrade.current_sha256}});
  assert.equal(requests[0].body.sheet,undefined);
  assert.equal(requests[0].body.cap,undefined);
  assert.equal(h.calls.some(call=>/\/(resume|upgrade-native|decision)$/.test(call.url)),false);
  assert.ok(h.document.body.textContent.includes('の納品書列：Regular'));
 }finally{await h.close();}
});

test('owner area display form sends only the selected copy mapping and reason',async()=>{
 const initial={...makeRun(),task_id:'hospital_pending_faxes',domains:['hospital'],pending_question:null};
 const h=await mount({initial,adminView:true,beforePost:async(url,body)=>{
  if(url.endsWith('/trial-area-names')){h.setRun({...initial,trial_area_names:body});return {data:h.run};}
 }});
 try{
  const form=[...h.document.querySelectorAll('form')].find(item=>item.textContent.includes('試用注文のエリア表示名'));
  assert.ok(form);
  assert.equal(h.calls.filter(call=>call.url.endsWith('/trial-area-names')).length,0);
  const inputs=form.querySelectorAll('input');
  await h.change(inputs[0],'OA');
  await h.change(form.querySelector('textarea'),JSON.stringify({'2F':'Flower','3F':'Moon'}));
  await h.change(inputs[1],'Owner approval for this copy only');
  await h.click(h.button('表示名を登録して再開'));
  const request=h.calls.find(call=>call.url.endsWith('/trial-area-names'));
  assert.deepEqual(request.body,{order_id:'OA',names:{'2F':'Flower','3F':'Moon'},reason:'Owner approval for this copy only'});
  assert.ok(h.document.body.textContent.includes('2F → Flower、3F → Moon'));
  assert.equal(request.body.sheet,undefined);
 }finally{await h.close();}
});

test('owner trial serving input is explicit and marked provisional without budget changes',async()=>{
 const initial={...makeRun(),task_id:'hospital_pending_faxes',domains:['hospital'],pending_question:null};
 const h=await mount({initial,adminView:true,beforePost:async(url,body)=>{
  if(url.endsWith('/trial-menu-amount')){h.setRun({...initial,provisional_menu_amount:body});return {data:h.run};}
 }});
 try{
  const form=[...h.document.querySelectorAll('form')].find(item=>item.textContent.includes('試用コピー専用の仮一人量'));
  assert.ok(form);
  assert.equal(h.calls.filter(call=>call.url.endsWith('/trial-menu-amount')).length,0);
  await h.change(form.querySelector('input:not([type])'),'Synthetic sauce');
  await h.change(form.querySelector('input[type=number]'),'1');
  await h.click(h.button('仮登録して再開'));
  const request=h.calls.find(call=>call.url.endsWith('/trial-menu-amount'));
  assert.deepEqual(request.body,{name:'Synthetic sauce',quantity:1,unit:'g',provisional:true,reason:'検証用仮設定。実運用の一人量は未確認。'});
  assert.equal(request.body.cap,undefined);
  assert.ok(h.document.body.textContent.includes('検証専用の仮設定：Synthetic sauce 1g'));
 }finally{await h.close();}
});

test('native upgrade sends the displayed binding hashes and generation only after owner action',async()=>{
 const initial={...makeRun('reconciliation_required'),generation:7,pending_question:null,native_upgrade:{previous_sha256:'a'.repeat(64),current_sha256:'b'.repeat(64),previous_sources:{hospital:{source_revision:'a'.repeat(40)}},current_sources:{hospital:{source_revision:'c'.repeat(40)}}}};
 const h=await mount({initial,adminView:true,beforePost:async(url,body)=>{
  if(url.endsWith('/upgrade-native')){h.setRun({...initial,status:'running',native_upgrade:null});return {data:h.run};}
 }});
 try{
  assert.equal(h.calls.filter(c=>c.url.endsWith('/upgrade-native')).length,0);
  await h.click(h.button('修正版へ引き継いで再開'));
  const request=h.calls.find(c=>c.url.endsWith('/upgrade-native'));
  assert.deepEqual(request.body,{generation:7,previous_sha256:'a'.repeat(64),current_sha256:'b'.repeat(64)});
  assert.ok(!h.document.body.textContent.includes('修正版へ引き継いで再開'));
 }finally{await h.close();}
});

test('hospital source selector and per-request cap use normal discovery and create contracts',async()=>{
 const source={...makeRun('completed'),id:'a'.repeat(32),task_id:'hospital_pending_faxes',domains:['hospital']};
 const h=await mount({initial:source,openInitial:false});
 try{
  await h.click([...h.document.querySelectorAll('.assistant-task')].find(b=>b.textContent.includes('確定済み注文')));
  const selector=h.document.querySelector('.assistant-fields select');
  assert.ok([...selector.options].some(option=>option.value===source.id));
  await h.change(selector,source.id);
  await h.wait(()=>h.calls.some(c=>c.url.endsWith('/target-lookups')&&c.body?.inputs?.source_run_id===source.id));
  await h.wait(()=>h.document.querySelector('.target-choice input'));
  await h.click(h.document.querySelector('.target-choice input'));
  await h.change(h.document.querySelector('.assistant-fields input[type="number"]'),'1.00');
  await h.click(h.button('この内容で始める'));
  const create=h.calls.findLast(c=>c.url===base+'/runs'&&c.method==='post');
  assert.equal(create.body.cap_cents,100);
  assert.equal(create.body.selection_id,'s1');
  assert.equal(create.body.source_copy,undefined);
 }finally{await h.close();}
});
test('copied FAX identifiers never share correction drafts and approval sends no unsent correction',async()=>{
 const fax={fax_id:'shared-fax',state:'awaiting_approval',snapshot:{name:'synthetic.pdf',facility:'合成施設',week:'合成週'},review:{id:'shared-review',summary:'原本照合済み',sheet:{fields:['数量'],rows:[[20]]},original:{id:'original',name:'synthetic.pdf'}}};
 const parent={...makeRun('running'),instruction:'元の依頼',task_id:'hospital_pending_faxes',domains:['hospital'],pending_question:null,fax_items:[structuredClone(fax)]};
 const copy={...structuredClone(parent),id:'r2',instruction:'訂正用コピー',task_id:'hospital_review_faxes'};
 const records=new Map([[parent.id,parent],[copy.id,copy]]);
 const h=await mount({initial:parent,beforeGet:async url=>{
  if(url===base+'/run-history')return {data:{items:[...records.values()],next:null}};
  const value=records.get(url.slice((base+'/runs/').length));if(value)return {data:structuredClone(value)};
 },beforePost:async(url,body)=>{
  if(url.endsWith('/decision')){const saved={...records.get('r1'),status:'completed'};records.set('r1',saved);return {data:saved};}
 }});
 try{
  const history=name=>[...h.document.querySelectorAll('.history-row')].find(button=>button.textContent.includes(name));
  await h.change(h.document.querySelector('.fax-item textarea'),'元の依頼だけの下書き');
  await h.click(history('訂正用コピー'));
  assert.equal(h.document.querySelector('.fax-item textarea').value,'');
  await h.change(h.document.querySelector('.fax-item textarea'),'コピーだけ18食');
  await h.click(history('元の依頼'));
  assert.equal(h.document.querySelector('.fax-item textarea').value,'元の依頼だけの下書き');
  records.set('r1',{...parent,fax_items:[{...fax,review:{...fax.review,id:'new-review'}}]});await h.poll();
  assert.equal(h.document.querySelector('.fax-item textarea').value,'');
  await h.change(h.document.querySelector('.fax-item textarea'),'この未送信訂正は承認へ混ぜない');
  await h.click(h.button('この内容で確定へ進む'));
  const decision=h.calls.findLast(call=>call.url.endsWith('/decision'));
  assert.equal(decision.url,base+'/runs/r1/faxes/shared-fax/decision');
  assert.deepEqual(decision.body,{review_id:'new-review',approve:true,message:''});
  assert.equal(copy.fax_items[0].review.sheet.rows[0][0],20);
 }finally{await h.close();}
});

test('question and ordinary review drafts are scoped by both request and current form',async()=>{
 for(const kind of ['question','review']){
  const parent=kind==='question'?makeRun():{...makeRun('running'),pending_question:null,task_review:{id:'shared-review',state:'awaiting_approval',summary:'合成確認',evidence:[],actions:[]}};
  parent.instruction='元の依頼';const copy={...structuredClone(parent),id:'r2',instruction:'別の依頼'};
  const records=new Map([[parent.id,parent],[copy.id,copy]]);
  const h=await mount({initial:parent,beforeGet:async url=>{
   if(url===base+'/run-history')return {data:{items:[...records.values()],next:null}};
   const value=records.get(url.slice((base+'/runs/').length));if(value)return {data:structuredClone(value)};
  }});
  try{
   const selector=kind==='question'?'.answer-panel textarea':'.review-decisions textarea';
   const history=name=>[...h.document.querySelectorAll('.history-row')].find(button=>button.textContent.includes(name));
   await h.change(h.document.querySelector(selector),'元の入力');await h.click(history('別の依頼'));
   assert.equal(h.document.querySelector(selector).value,'');
   await h.change(h.document.querySelector(selector),'別の入力');await h.click(history('元の依頼'));
   assert.equal(h.document.querySelector(selector).value,'元の入力');
   records.set('r1',kind==='question'?{...parent,pending_question:{...parent.pending_question,question_id:'new-question'}}:{...parent,task_review:{...parent.task_review,id:'new-review'}});
   await h.poll();assert.equal(h.document.querySelector(selector).value,'');
   assert.equal(h.calls.filter(call=>call.method==='post').length,0);
  }finally{await h.close();}
 }
});

test('unknown text answers and corrections preserve their exact submitted draft without resending',async()=>{
 for(const kind of ['question','review','fax']){
  const fax={fax_id:'fax-text',state:'awaiting_approval',snapshot:{name:'synthetic.pdf',facility:'合成施設',week:'合成週'},review:{id:'fax-review-text',summary:'確認',sheet:{fields:['数量'],rows:[[20]]},original:{id:'original',name:'synthetic.pdf'}}};
  const initial=kind==='question'?makeRun():kind==='fax'?{...makeRun('running'),task_id:'hospital_review_faxes',domains:['hospital'],pending_question:null,fax_items:[fax]}:{...makeRun('running'),pending_question:null,task_review:{id:'review-unknown-text',state:'awaiting_approval',summary:'確認',evidence:[],actions:[]}};
  const h=await mount({initial,beforePost:async url=>{if(/\/(reply|decision)$/.test(url))throw {response:{status:503}};}});
  try{
   const selector=kind==='question'?'.answer-panel textarea':kind==='fax'?'.fax-item textarea':'.review-decisions textarea';
   await h.change(h.document.querySelector(selector),'保存されるべき明示回答');
   await h.click(h.button(kind==='question'?'回答して続ける':'訂正を依頼する'));
   assert.equal(h.document.querySelector(selector).value,'保存されるべき明示回答');
   assert.equal(h.document.querySelector(selector).disabled,true);
   const request=h.calls.find(call=>call.method==='post');assert.equal(request.body.message,'保存されるべき明示回答');
   if(kind!=='question')assert.equal(request.body.approve,false);
   await h.poll();assert.equal(h.calls.filter(call=>call.method==='post').length,1);
   assert.equal(h.document.querySelector(selector).value,'保存されるべき明示回答');
  }finally{await h.close();}
 }
});

test('ordinary approval never submits text entered for an unsubmitted correction',async()=>{
 const initial={...makeRun('running'),pending_question:null,task_review:{id:'review-note',state:'awaiting_approval',summary:'確認',evidence:[],actions:[]}};
 const h=await mount({initial});
 try{
  await h.change(h.document.querySelector('.review-decisions textarea'),'未送信の訂正');
  await h.click(h.button('この内容で進める'));
  assert.deepEqual(h.calls.find(call=>call.url.endsWith('/decision')).body,{review_id:'review-note',approve:true,message:''});
 }finally{await h.close();}
});

async function mount({initial=null,targets,adminView=false,beforeGet,beforePost,openInitial=true}={}){
 const dom=new JSDOM('<div id="root"></div>',{url:'http://localhost/assistant',pretendToBeVisual:true});const saved=new Map();
 for(const key of ['window','document','navigator','HTMLElement','Element','Node','Event','MouseEvent','HTMLInputElement','HTMLSelectElement','HTMLTextAreaElement','FormData']){saved.set(key,Object.getOwnPropertyDescriptor(global,key));Object.defineProperty(global,key,{configurable:true,writable:true,value:dom.window[key]});}
 saved.set('IS_REACT_ACT_ENVIRONMENT',Object.getOwnPropertyDescriptor(global,'IS_REACT_ACT_ENVIRONMENT'));global.IS_REACT_ACT_ENVIRONMENT=true;
 const dialog=dom.window.HTMLDialogElement.prototype;
 dialog.showModal ??= function(){this.open=true;};
 dialog.close ??= function(){this.open=false;};
 const React=require('react'),{createRoot}=require('react-dom/client');const intervals=[],timeouts=[],calls=[],cache=new Map();let run=initial;
 const api={async get(url,options){calls.push({method:'get',url,options});if(beforeGet){const override=await beforeGet(url,options);if(override)return override;}if(url.includes('/artifacts/'))return {data:new Blob(['synthetic artifact'])};if(url.includes('/question-drawings/'))return {data:new Blob(['<svg/>'],{type:'image/svg+xml'})};if(url===base+'/config')return {data:config};if(url===base+'/tasks')return {data:tasks};if(url===base+'/budget')return {data:config.budget};if(url===base+'/runs')return {data:run?[run]:[]};if(url===base+'/run-history')return {data:{items:run?[run]:[],next:null}};if(url===base+'/run-lookup')return {data:{run:run&&run.request_key===options?.params?.request_key?run:null}};if(url===base+'/runs/r1')return {data:structuredClone(run)};throw Error(url);},async post(url,body,options){calls.push({method:'post',url,options,body:JSON.parse(JSON.stringify(body||{}))});if(beforePost){const result=await beforePost(url,body,options);if(result)return result;}if(url.endsWith('/target-lookups')){const result=await(targets?targets(url,body):{selection_id:'s1',choices:[{key:'2026-11',label:'11月の勤務計画',data:{}}],schools:[],layouts:[]});return {data:{lookup_id:body.request_key,state:'completed',result:{inputs:{month:'2026-11',...body.inputs},month_choices:[{month:'2026-11',label:'2026年11月',reason:'登録済みの条件で作成します'}],...result}}};};if(url===base+'/runs'){run=makeRun();return {data:structuredClone(run)};}if(url.endsWith('/reply')){run={...run,status:'running',pending_question:null,task_review:{id:'review-1',state:'awaiting_approval',summary:'作成した勤務表を確認してください',evidence:[{operation:'shift_get_run',data:{assignments:[{staff_name:'合成人員',work_date:'2026-11-02',position:'担当',quantity:0}]}},{operation:'shift_get_constraints',data:{rows:[{reason:'全件表示の確認'}]}}],actions:[]}};return {data:run};}if(url.endsWith('/decision')){run={...run,status:body.approve?'completed':'running',task_review:{...run.task_review,state:body.approve?'approved':'needs_correction'},artifacts:body.approve?[{id:'a1',name:'勤務表.xlsx',size:1000}]:[]};return {data:run};}if(url.endsWith('/stop')){run={...run,status:'stopped'};return {data:run};}if(url.endsWith('/rollback')){run={...run,status:'rolled_back',task_review:null};return {data:run};}throw Error(url);}};
 function businessResponse(value){
  if(!value?.id || !value.status)return value;
  if(value.business)return value;
  let state=value.status==='completed'?'completed':['stopped','rolled_back','stop_pending','rollback_stop_pending'].includes(value.status)?'archived':['reconciliation_required','failed','budget_reached'].includes(value.status)?'checking':value.status==='waiting_input'&&value.task_id==='lunch_import'&&!value.events?.some(e=>e.kind==='source')?'source':value.status==='waiting_input'&&value.pending_question?'question':value.status==='running'&&(value.task_review?.state==='awaiting_approval'||value.fax_items?.some(f=>f.state==='awaiting_approval'))?'review':'working';
  const titles={completed:'作業が完了しました',archived:'以前の試用記録',checking:'処理結果を確認しています',source:'原本を添付してください',question:'この質問にお答えください',review:'内容を確認してください',working:'作業を進めています'};
  if(state==='working'&&value.task_review?.state==='needs_correction')titles.working='訂正内容を反映しています';
  if(value.status==='failed')return {...value,business:{state:'checking',title:'作業を続けられませんでした',message:'同じ依頼を再送せず、管理者にこの依頼の状況を確認してください。',next_action:'none'},business_messages:value.conversation||[]};
  return {...value,business:{state,title:titles[state],message:state==='checking'?'同じ依頼を再送せずにお待ちください。作業一覧から進み具合を確認できます。':state==='completed'?'保存・出力が完了しました。':'質問に答え、内容を確認してください。',next_action:({question:'answer',review:'approve',source:'source',completed:'outputs'})[state]||'none'},business_messages:value.conversation||[]};
 }
 const rawGet=api.get,rawPost=api.post;
 api.get=async(...args)=>{const result=await rawGet(...args);return {...result,data:Array.isArray(result.data)?result.data.map(businessResponse):result.data?.items?{...result.data,items:result.data.items.map(businessResponse)}:businessResponse(result.data)};};
 api.post=async(...args)=>{const result=await rawPost(...args);return {...result,data:businessResponse(result.data)};};
 function load(file){if(cache.has(file))return cache.get(file);const exports={};cache.set(file,exports);const source=fs.readFileSync(file,'utf8');const code=ts.transpileModule(source,{fileName:file,compilerOptions:{module:ts.ModuleKind.CommonJS,target:ts.ScriptTarget.ES2022,jsx:ts.JsxEmit.ReactJSX,esModuleInterop:true}}).outputText;vm.runInNewContext(code,{exports,require(name){if(name==='next/link')return {__esModule:true,default:({href,children,...props})=>React.createElement('a',{href,...props},children)};if(name.endsWith('/apiClient'))return {apiClient:api};if(name.startsWith('.')){const target=path.resolve(path.dirname(file),name);return load(fs.existsSync(target+'.ts')?target+'.ts':target+'.tsx');}return require(name);},setTimeout(fn,delay){if(delay===5000){timeouts.push(fn);return 0;}const timer=setTimeout(fn,delay);if(delay>=60000)timer.unref();return timer;},clearTimeout,setInterval(fn,delay){intervals.push({fn,delay,active:true});return intervals.length;},clearInterval(id){if(intervals[id-1])intervals[id-1].active=false;},crypto:require('node:crypto').webcrypto,URL,FormData:dom.window.FormData,document:dom.window.document,window:dom.window,console});return exports;}
 const screen=load(path.resolve(__dirname,'../src/pages/assistant.tsx'));const root=createRoot(document.getElementById('root'));const settle=async(fn=()=>{})=>React.act(async()=>{await fn();await new Promise(r=>setTimeout(r,0));});
 api.put=async(url,body)=>{calls.push({method:'put',url,body:JSON.parse(JSON.stringify(body))});if(url.endsWith('/provider'))config.provider_id=body.provider;return {data:config};};
 await settle(()=>root.render(React.createElement(screen.AssistantScreen,{adminView})));
 const h={document:dom.window.document,calls,retryLoad:()=>settle(()=>timeouts.shift()()),tick:()=>intervals.findLast(t=>t.active&&t.delay===2500)?.fn(),get run(){return run},setRun(value){run=value},settle,async poll(delay=2500){const timer=intervals.findLast(t=>t.active&&t.delay===delay);assert.ok(timer,"active polling timer");await settle(()=>timer.fn());},button(text){const found=[...document.querySelectorAll('button')].filter(b=>b.textContent.trim()===text);assert.equal(found.length,1,`button ${text}: ${document.body.textContent}`);return found[0];},async click(button){await settle(()=>button.click())},async change(input,value){await settle(()=>{Object.getOwnPropertyDescriptor(input.tagName==='TEXTAREA'?window.HTMLTextAreaElement.prototype:input.tagName==='SELECT'?window.HTMLSelectElement.prototype:window.HTMLInputElement.prototype,'value').set.call(input,value);input.dispatchEvent(new window.Event('input',{bubbles:true}));input.dispatchEvent(new window.Event('change',{bubbles:true}));});},async wait(predicate){const end=Date.now()+3000;while(!predicate()){assert.ok(Date.now()<end,document.body.textContent);await settle(()=>new Promise(r=>setTimeout(r,20)));}},async close(){await settle(()=>root.unmount());dom.window.close();for(const[key,d]of saved){if(d)Object.defineProperty(global,key,d);else delete global[key];}}};
 // Existing run-detail scenarios explicitly enter through history, as an operator does.
 if(initial && openInitial && !['completed','stopped','rolled_back','failed'].includes(initial.status)) {
  await h.click(h.document.querySelector('.history-row'));
 }
 return h;
}
test('resource pages use independent cursors and keep off-page waiting counts visible',async()=>{
 const initial={...makeRun('running'),task_id:'hospital_pending_faxes',domains:['hospital'],pending_question:null};
 const h=await mount({initial,adminView:true,beforeGet:async(url,options)=>{
  if(url!==base+'/runs/r1')return;
  const p=options.params;
  return {data:{...initial,fax_items:[],fax_page:{state:p.fax_state,summary:{total:12,states:{awaiting_approval:2}},next_after:p.faxes_after?null:5},
   artifacts:[{id:'a'+p.artifacts_after,name:'output-'+p.artifacts_after,size:1}],artifact_page:{next_after:p.artifacts_after?null:50}}};
 }});
 try{
  const nav=kind=>h.document.querySelector(`nav[aria-label="${kind}"]`);
  assert.match(nav('FAXのページ').textContent,/全12件・確認待ち2件/);
  assert.match(h.document.querySelector('.next-action').textContent,/内容を確認/);
  await h.click(nav('FAXのページ').querySelector('[aria-label="次のページ"]'));
  assert.equal(h.calls.findLast(c=>c.url===base+'/runs/r1').options.params.faxes_after,5);
  await h.click(nav('ファイルのページ').querySelector('[aria-label="次のページ"]'));
  const params=h.calls.findLast(c=>c.url===base+'/runs/r1').options.params;
  assert.equal(params.artifacts_after,50);assert.equal(params.faxes_after,5);
  await h.change(nav('FAXのページ').querySelector('select'),'awaiting_approval');
  const filtered=h.calls.findLast(c=>c.url===base+'/runs/r1').options.params;
  assert.equal(filtered.faxes_after,0);assert.equal(filtered.fax_state,'awaiting_approval');assert.equal(filtered.artifacts_after,50);
  assert.equal(h.calls.filter(c=>c.method==='post').length,0);
 }finally{await h.close();}
});
test('late progress success or failure cannot reopen a dismissed request',async()=>{
 for(const fail of [false,true]){
  let release,reads=0;
  const h=await mount({initial:makeRun('running'),beforeGet:async url=>{
   if(url===base+'/runs/r1'&&++reads>1){await new Promise(r=>release=r);if(fail)throw Error('stale transport failure');return {data:makeRun('failed')};}
  }});
  try{
   await h.settle(()=>{h.tick();});
   assert.equal(typeof release,'function');
   await h.click(h.button('作業一覧に戻る'));
   release();await h.settle();
   assert.equal(h.document.querySelector('.active-work'),null);
   assert.ok(h.document.querySelector('.request-panel'));
   assert.doesNotMatch(h.document.body.textContent,/stale transport failure/);
  }finally{release?.();await h.close();}
 }
});
test('entry never selects a single old request, regardless of its unfinished state',async()=>{
 for(const status of ['waiting_input','running','reconciliation_required','stop_pending','rollback_stop_pending']){
  const initial={...makeRun(status),domains:['school-lunch'],instruction:'以前の給食作業'};
  const h=await mount({initial,openInitial:false});try{
   assert.ok(h.document.querySelector('.request-panel'));
   assert.equal(h.document.querySelector('.active-work'),null);
   assert.equal(h.calls.filter(c=>c.url===base+'/runs/r1').length,0);
   assert.equal(h.calls.filter(c=>c.method==='post').length,0);
   await h.click(h.document.querySelector('.history-row'));
   assert.match(h.document.querySelector('.active-work').textContent,/以前の給食作業/);
   await h.click(h.document.querySelector('.assistant-footer button'));
   assert.ok(h.document.querySelector('.request-panel'));
   assert.equal(h.document.querySelector('.active-work'),null);
   assert.equal(h.calls.filter(c=>c.method==='post').length,0);
  }finally{await h.close();}
 }
});
test('stop recheck shows progress and an unchanged pending result without inventing completion',async()=>{
 let release;const initial=makeRun('stop_pending');
 const h=await mount({adminView:true,initial,beforePost:async url=>{if(url.endsWith('/stop')){await new Promise(r=>release=r);return {data:initial};}}});try{
  await h.click(h.button('停止を再確認する'));
  assert.match(h.document.body.textContent,/接続先へ停止状況を確認しています/);
  assert.equal(h.button('操作結果を確認中…').disabled,true);
  release();await h.settle();
  assert.match(h.document.body.textContent,/停止を再確認しました/);
  assert.match(h.document.body.textContent,/停止完了はまだ確認できていません/);
  assert.doesNotMatch(h.document.querySelector('.next-action').textContent,/作業を停止しました/);
  assert.equal(h.button('停止を再確認する').disabled,false);
  assert.equal(h.calls.filter(c=>c.url.endsWith('/stop')).length,1);
 }finally{release?.();await h.close();}
});
test('late answer response cannot reopen a request after returning to the task list',async()=>{
 let release;const h=await mount({initial:makeRun(),beforePost:async url=>{if(url.endsWith('/reply')){await new Promise(r=>release=r);return {data:makeRun('stopped')};}}});try{
  await h.click(h.button('登録内容で進める'));
  await h.click(h.button('作業一覧に戻る'));
  release();await h.settle();
  assert.equal(h.document.querySelector('.active-work'),null);
  assert.ok(h.document.querySelector('.request-panel'));
  assert.doesNotMatch(h.document.body.textContent,/停止の確認が完了しました/);
 }finally{release?.();await h.close();}
});
test('unknown stop response remains visibly uncertain and does not resubmit',async()=>{
 const h=await mount({adminView:true,initial:makeRun('stop_pending'),beforePost:async url=>{if(url.endsWith('/stop'))throw {response:{status:503}};}});try{
  await h.click(h.button('停止を再確認する'));
  assert.match(h.document.body.textContent,/操作結果を受信できませんでした/);
  assert.match(h.document.body.textContent,/停止完了とは判断せず/);
  assert.equal(h.calls.filter(c=>c.url.endsWith('/stop')).length,1);
  assert.equal(h.document.querySelector('.assistant-error'),null);
 }finally{await h.close();}
});
test('restart reconciliation resumes once and displays the same saved question',async()=>{
 let h;h=await mount({adminView:true,initial:{...makeRun('reconciliation_required'),pending_question:null},beforePost:async url=>{
  if(url.endsWith('/resume')){h.setRun(makeRun());return {data:h.run};}
 }});try{
  assert.equal(h.document.querySelector('.answer-panel'),null);
  await h.click(h.button('保存済みの結果を確認して再開'));
  const request=h.calls.filter(c=>c.url.endsWith('/resume'));
  assert.equal(request.length,1);assert.equal(request[0].options.timeout,300000);
  assert.match(h.document.querySelector('.answer-panel').textContent,/登録内容で作成しますか/);
  assert.equal(h.calls.filter(c=>c.url.endsWith('/reply')).length,0);
  assert.equal(h.calls.filter(c=>c.url===base+'/runs'&&c.method==='post').length,0);
 }finally{await h.close();}
});
test('selection auto-loads, exact question reply, approval and output stay in one screen',async()=>{
 const h=await mount();try{
  assert.equal(h.document.querySelector('.assistant-domain-tabs'),null);assert.equal(h.document.querySelectorAll('.task-domain-group').length,3);const task=[...h.document.querySelectorAll('.assistant-task')].find(b=>b.textContent.includes('翌月のシフト案'));await h.click(task);
  await h.wait(()=>!h.button('この内容で始める').disabled);assert.equal(h.calls.filter(c=>c.url.endsWith('/target-lookups')).length,1);
  assert.equal(h.document.querySelector('input[name=target]'),null);await h.wait(()=>!h.button('この内容で始める').disabled);await h.click(h.button('この内容で始める'));
  assert.equal(h.document.querySelector('.request-panel'),null);assert.match(h.document.querySelector('.answer-panel').textContent,/登録内容で作成しますか/);assert.doesNotMatch(h.document.body.textContent,/月次予算|使用額/);
  await h.click(h.button('登録内容で進める'));const reply=h.calls.find(c=>c.url.endsWith('/reply'));assert.equal(reply.body.question_id,'question-1');assert.equal(reply.body.option,'登録内容で進める');
  assert.match(h.document.querySelector('.review-panel').textContent,/合成人員/);assert.ok(h.document.querySelector('table').textContent.includes('0'));assert.ok(h.document.querySelector('.correction-panel'));assert.equal(h.document.querySelector('.review-panel details.evidence'),null);assert.match(h.document.querySelector('.review-panel').textContent,/全件表示の確認/);assert.equal(h.document.querySelectorAll('.review-panel .evidence').length,2);assert.equal(h.document.querySelectorAll('.review-panel details:not(:has(pre))').length,0);
  await h.click(h.button('この内容で進める'));assert.match(h.document.body.textContent,/作業が完了しました/);assert.ok(h.button('ダウンロード'));assert.equal(h.document.querySelector('.work-controls'),null);
  await h.click(h.button('別の作業を始める'));assert.ok(h.document.querySelector('.request-panel'));assert.equal(h.document.querySelector('.active-work'),null);
 }finally{await h.close();}
});
test('all twelve tasks use business questions, approval and completion without runtime controls',async()=>{
 const ids=['hospital_pending_faxes','hospital_review_faxes','hospital_outputs','shift_next_month','shift_wishes','shift_absence','shift_check','shift_export','lunch_import','lunch_daily_bundle','lunch_procurement','lunch_month_exports'];
 for(const id of ids){
  const initial={...makeRun(),task_id:id,domains:[id.startsWith('hospital_')?'hospital':id.startsWith('shift_')?'shift':'school-lunch'],events:[{kind:'source',payload:{}}]};
  const h=await mount({initial});try{
   assert.ok(h.document.querySelector('.answer-panel'),id);
   assert.equal(h.document.querySelector('.work-controls'),null,id);
   await h.click(h.button('登録内容で進める'));
   assert.ok(h.document.querySelector('.review-panel'),id);
   await h.click(h.button('この内容で進める'));
   assert.match(h.document.body.textContent,/作業が完了しました/,id);
   assert.ok(h.button('ダウンロード'),id);
   assert.equal(h.calls.filter(c=>/\/(stop|rollback|resume|reconcile-business)$/.test(c.url)).length,0,id);
   assert.doesNotMatch(h.document.querySelector('.active-work').textContent,/question-1|review-1|再開する|停止を再確認/);
  }finally{await h.close();}
 }
});
test('registered work days are proposed with reasons and selecting a day needs no new request',async()=>{
 const requests=[];const h=await mount({targets:async(url,{inputs})=>{
  requests.push(inputs);
  return {selection_id:'registered-days',choices:inputs.facility_id?[{key:'menu-a',label:'7月1日の献立',data:{service_date:'2026-07-01'}},{key:'menu-b',label:'7月2日の献立',data:{service_date:'2026-07-02'}}]:[],schools:[{id:8,name:'合成登録校'}],layouts:[],work_days:inputs.facility_id?[{service_date:'2026-07-01',menu_names:['にんじんの煮物'],menu_count:1,missing:['動線図'],reason:'動線図が未作成です'},{service_date:'2026-07-02',menu_names:['じゃがいもの煮物'],menu_count:1,missing:['作業工程表'],reason:'作業工程表が未作成です'}]:[]};
 }});try{
  await h.click([...h.document.querySelectorAll('.assistant-task')].find(b=>b.textContent.includes('一括作成')));
  await h.wait(()=>h.document.querySelector('input[name=school]'));
  assert.equal(h.document.querySelector('input[type=date]'),null);assert.deepEqual(Object.keys(requests[0]),[]);
  await h.click(h.document.querySelector('input[name=school]'));
  await h.wait(()=>h.document.querySelectorAll('.work-day-proposals button').length===2);
  assert.match(h.document.querySelector('.work-day-proposals').textContent,/おすすめ：7月1日/);
  assert.match(h.document.querySelector('.work-day-proposals').textContent,/にんじんの煮物.*動線図が未作成/);
  const before=requests.length;
  await h.click(h.document.querySelectorAll('.work-day-proposals button')[0]);
  await h.click(h.document.querySelectorAll('.work-day-proposals button')[1]);
  assert.equal(requests.length,before);
  assert.equal(h.document.querySelector('input[name=school]').checked,true);
  await h.wait(()=>!h.button('この内容で始める').disabled);await h.click(h.button('この内容で始める'));const call=h.calls.find(c=>c.url===base+'/runs'&&c.method==='post');assert.deepEqual(call.body.target_keys,['menu-b']);assert.equal(call.body.selection_id,'registered-days');
 }finally{await h.close();}
});
test('an old school lookup cannot replace the newly selected school proposal',async()=>{
 let release;const h=await mount({targets:async(url,{inputs})=>{
  if(inputs.facility_id===1)return new Promise(resolve=>release=resolve);
  return {selection_id:'school-b',choices:[],schools:[{id:1,name:'学校A'},{id:2,name:'学校B'}],layouts:[],work_days:inputs.facility_id===2?[{service_date:'2026-07-02',menu_names:['学校Bの献立'],menu_count:1,missing:['動線図'],reason:'動線図が未作成です'}]:[]};
 }});try{
  await h.click([...h.document.querySelectorAll('.assistant-task')].find(b=>b.textContent.includes('一括作成')));
  await h.wait(()=>h.document.querySelectorAll('input[name=school]').length===2);
  const choices=[...h.document.querySelectorAll('input[name=school]')];
  await h.click(choices[0]);await h.wait(()=>!!release);
  // Leave the first lookup pending, then choose a different school.
  await h.click(h.button('作業を選び直す'));
  await h.click([...h.document.querySelectorAll('.assistant-task')].find(b=>b.textContent.includes('一括作成')));
  await h.wait(()=>h.document.querySelectorAll('input[name=school]').length===2);
  await h.click(h.document.querySelectorAll('input[name=school]')[1]);
  await h.wait(()=>h.document.body.textContent.includes('学校Bの献立'));
  await h.settle(()=>release({selection_id:'school-a',choices:[],schools:[],layouts:[],work_days:[{service_date:'2026-07-01',menu_names:['古い学校A'],menu_count:1,missing:[],reason:'保存あり'}]}));
  assert.match(h.document.body.textContent,/学校Bの献立/);assert.doesNotMatch(h.document.body.textContent,/古い学校A/);
 }finally{await h.close();}
});
test('calendar remains available for a day outside the suggestions and retrieves its registered menus',async()=>{
 const requests=[];const h=await mount({targets:async(url,{inputs})=>{
  requests.push(inputs);
  const manual=inputs.service_date==='2026-07-05';
  return {selection_id:manual?'manual-day':'suggestions',choices:inputs.facility_id?[{key:manual?'manual-menu':'proposed-menu',label:manual?'別の日の登録献立':'提案日の献立',data:{service_date:manual?'2026-07-05':'2026-07-01'}}]:[],schools:[{id:8,name:'合成登録校'}],layouts:[],work_days:inputs.facility_id?[{service_date:'2026-07-01',menu_names:['提案日の献立'],menu_count:1,missing:['動線図'],reason:'動線図が未作成です'}]:[]};
 }});try{
  await h.click([...h.document.querySelectorAll('.assistant-task')].find(b=>b.textContent.includes('一括作成')));
  await h.wait(()=>h.document.querySelector('input[name=school]'));
  await h.click(h.document.querySelector('input[name=school]'));
  await h.wait(()=>h.document.querySelector('.work-day-proposals button'));
  const calendar=h.document.querySelector('input[type=date]');assert.ok(calendar);
  assert.match(calendar.closest('label').textContent,/別の日を指定する/);
  await h.change(calendar,'2026-07-05');await h.wait(()=>h.document.body.textContent.includes('別の日の登録献立'));
  assert.ok(requests.some(input=>input.facility_id===8&&input.service_date==='2026-07-05'));
  await h.wait(()=>!h.button('この内容で始める').disabled);await h.click(h.button('この内容で始める'));
  const call=h.calls.find(call=>call.url===base+'/runs'&&call.method==='post');
  assert.equal(call.body.selection_id,'manual-day');assert.deepEqual(call.body.target_keys,['manual-menu']);
 }finally{await h.close();}
});

test('an unanswered task resumes and a changed question retires the typed reply',async()=>{
 const h=await mount({initial:makeRun()});try{
  assert.ok(h.document.querySelector('.answer-panel'));await h.change(h.document.querySelector('textarea'),'古い質問への回答');h.setRun({...h.run,pending_question:{...h.run.pending_question,question_id:'q2',text:'新しい確認です',options:[]}});await h.poll();assert.equal(h.document.querySelector('textarea').value,'');assert.match(h.document.querySelector('.answer-panel').textContent,/新しい確認/);
 }finally{await h.close();}
});
test('monthly source request has one attachment action; remote stop uncertainty remains retryable',async()=>{
 const initial={...makeRun(),task_id:'lunch_import',domains:['school-lunch'],task_inputs:{inputs:{facility_id:1,month:'2026-11'},targets:[{label:'合成校',data:{}}]}};const h=await mount({adminView:true,initial});try{
  assert.ok(h.document.querySelector('input[type=file]'));assert.equal(h.document.querySelector('textarea'),null);assert.equal(h.button('原本を添付して続ける').disabled,true);
  const fileInput=h.document.querySelector('input[type=file]'),checkbox=h.document.querySelector('.answer-panel input[type=checkbox]');
  await h.click(checkbox);
  for(let i=0;i<20;i++){
   await h.poll();
   assert.equal(h.document.querySelectorAll('input[type=file]').length,1);
   assert.equal(h.document.querySelector('input[type=file]'),fileInput);
   assert.equal(h.document.querySelector('.answer-panel input[type=checkbox]'),checkbox);
   assert.equal(checkbox.checked,true);
   assert.equal([...h.document.querySelectorAll('summary')].filter(x=>x.textContent==='保存済みの全履歴').length,1);
  }
  h.setRun({...initial,status:'stop_pending'});await h.poll();assert.equal(h.button('停止を再確認する').disabled,false);assert.doesNotMatch(h.document.querySelector('.next-action').textContent,/この画面でお待ち/);await h.click(h.button('停止を再確認する'));assert.match(h.document.querySelector('.next-action').textContent,/作業を停止しました/);assert.equal(h.calls.filter(c=>c.url.endsWith('/stop')).length,1);
  assert.equal(h.document.querySelectorAll('input[type=file]').length,0);
 }finally{await h.close();}
});
test('correction sends the current review and failure reason stays visible',async()=>{
 const initial={...makeRun('running'),pending_question:null,task_review:{id:'review-current',state:'awaiting_approval',summary:'勤務表を確認してください',evidence:[],actions:[]}};
 const h=await mount({initial});try{
  assert.equal(h.button('訂正を依頼する').disabled,true);
  await h.change(h.document.querySelector('textarea'),'11月2日の担当を確認してください');await h.click(h.button('訂正を依頼する'));
  const call=h.calls.find(c=>c.url.endsWith('/decision'));assert.deepEqual(call.body,{review_id:'review-current',approve:false,message:'11月2日の担当を確認してください'});assert.match(h.document.body.textContent,/訂正内容を反映しています/);
  h.setRun({...h.run,status:'failed',conversation:[{id:'failure-message',role:'assistant',text:'半日勤務の設定が不足しています。'}]});await h.poll();assert.match(h.document.querySelector('.next-action').textContent,/管理者にこの依頼の状況を確認/);assert.equal(h.run.conversation[0].text,'半日勤務の設定が不足しています。');assert.equal(h.document.querySelector('.work-controls'),null);assert.ok(h.button('作業一覧に戻る'));
 }finally{await h.close();}
});

test('drawing selection and hover are linked, require confirmation and retire on next question',async()=>{
 const map={title:'登録済み原本',sha256:'a'.repeat(64),view_box:[0,0,900,600],hotspots:[{id:'table',name:'下処理台',option:'下処理台',bounds:[100,100,200,100]},{id:'kettle',name:'釜B',option:'釜B',bounds:[500,400,80,80]}]};
 const run=makeRun();run.pending_question.question_map=map;const h=await mount({initial:run});try{
  await h.wait(()=>h.document.querySelector('.drawing-canvas img'));
  assert.equal(h.button('この場所で回答する').disabled,true);
  await h.settle(()=>h.document.querySelector('.drawing-canvas img').dispatchEvent(new window.Event('load')));
  const area=h.document.querySelector('[aria-label="図面：釜B"]');await h.click(area);
  assert.equal(h.calls.filter(c=>c.url.endsWith('/reply')).length,0);
  assert.equal(h.button('2　釜B').getAttribute('aria-pressed'),'true');
  await h.settle(()=>h.button('1　下処理台').dispatchEvent(new window.MouseEvent('mouseover',{bubbles:true})));
  assert.ok(h.document.querySelector('[aria-label="図面：下処理台"]').classList.contains('active'));
  h.setRun({...run,pending_question:{...run.pending_question,question_id:'next-question'}});await h.poll();
  assert.equal(h.button('この場所で回答する').disabled,true);assert.doesNotMatch(h.document.querySelector('.drawing-question').textContent,/選択中：釜B/);
  await h.wait(()=>h.document.querySelector('.drawing-canvas img'));await h.settle(()=>h.document.querySelector('.drawing-canvas img').dispatchEvent(new window.Event('load')));
  await h.click(h.button('2　釜B'));await h.click(h.button('この場所で回答する'));
  assert.deepEqual(h.calls.find(c=>c.url.endsWith('/reply')).body,{message:'釜B',question_id:'next-question',option:'釜B'});
 }finally{await h.close();}
});
test('failed original image blocks answers rather than showing generic text fallback',async()=>{
 const run=makeRun();run.pending_question.question_map={title:'原本',sha256:'b'.repeat(64),view_box:[0,0,100,100],hotspots:[{id:'a',name:'釜A',option:'釜A',bounds:[10,10,20,20]}]};const h=await mount({initial:run});try{
  await h.wait(()=>h.document.querySelector('.drawing-canvas img'));await h.settle(()=>h.document.querySelector('.drawing-canvas img').dispatchEvent(new window.Event('error')));
  assert.match(h.document.querySelector('[role=alert]').textContent,/原本図面を表示できません/);assert.equal(h.button('この場所で回答する').disabled,true);assert.equal(h.document.querySelector('.answer-panel textarea'),null);assert.equal(h.calls.filter(c=>c.url.endsWith('/reply')).length,0);
 }finally{await h.close();}
});

test('grouping confirmation presents both direct choices and posts the current question identity',async()=>{
 const run=makeRun();run.pending_question={...run.pending_question,question_id:'grouping-current',text:'この工程は一緒に調理しましたか？',options:['一緒に調理しました','別々に調理しました'],process_context:{answered:2,total:3,kind:'grouping'}};
 const h=await mount({initial:run});try{
  assert.equal(h.document.querySelector('.answer-panel textarea'),null);
  assert.equal(h.document.querySelector('.drawing-question'),null);
  assert.ok(h.button('一緒に調理しました'));await h.click(h.button('別々に調理しました'));
  assert.deepEqual(h.calls.find(c=>c.url.endsWith('/reply')).body,{message:'別々に調理しました',question_id:'grouping-current',option:'別々に調理しました'});
 }finally{await h.close();}
});

test('shift review puts matrix, wish result and changes before approval without internal settings',async()=>{
 const days=[{date:'2026-08-01',label:'8/1',weekday:'土',weekend:true},{date:'2026-08-02',label:'8/2',weekday:'日',weekend:true}];
 const initial={...makeRun('running'),pending_question:null,task_review:{id:'review-shift',state:'awaiting_approval',summary:'希望休を反映しました',evidence:[{operation:'shift_get_settings',data:{internal_setting:'見せない内部設定'}}],actions:[{parameters:{body:{candidate_revision:'secret-revision'}}}]},
 shift_review:{period:'2026-08-01 ～ 2026-08-02',days,matrix:[{name:'試験A',cells:[{date:'2026-08-01',text:'調理 / 日勤'},{date:'2026-08-02',text:'休み'}]}],constraints:[{'職員':'試験A','日付':'2026-08-02','指定':'希望休','適用':'希望','結果':'休み','反映':'反映済み'}],shortages:[],issues:[],constraints_known:true,validation_known:true,blocking:false,demand_known:true,comparison_available:true,comparison:'確定済み勤務表との比較',changes:[{'職員':'試験A','変更前':'調理 / 日勤','変更後':'休み'}],reflected:1,unreflected:0}};
 const h=await mount({initial});try{
  assert.match(h.document.querySelector('.shift-matrix').textContent,/試験A.*調理.*休み/);
  assert.match(h.document.querySelector('.shift-checks').textContent,/1 \/ 1件を反映/);
  assert.match(h.document.querySelector('.review-panel').textContent,/変更前.*変更後/);
  assert.doesNotMatch(h.document.querySelector('.review-panel').textContent,/見せない内部設定|candidate_revision|secret-revision/);
  assert.equal(h.document.querySelectorAll('.shift-weeks button').length,1);
  await h.click(h.button('この内容で進める'));assert.equal(h.calls.find(c=>c.url.endsWith('/decision')).body.review_id,'review-shift');
 }finally{await h.close()}
});

test('inspection and export approvals never claim they will confirm a schedule',async()=>{
 for(const task of ['shift_check','shift_export']){
  const initial={...makeRun('running'),task_id:task,pending_question:null,
   task_review:{id:'review-readonly',state:'awaiting_approval',summary:'検査または出力',evidence:[],actions:[]},
   shift_review:{period:'2026-08',days:[],matrix:[],constraints:[],shortages:[],issues:[],constraints_known:true,validation_known:true,blocking:false,demand_known:true,comparison_available:false,comparison:'なし',changes:[],reflected:0,unreflected:0}};
  const h=await mount({initial});try{
   const content=h.document.querySelector('.review-panel').textContent;
   assert.doesNotMatch(content,/勤務表を確定して/);
   assert.match(content,task==='shift_check'?/勤務表・条件は変更しません/:/確定済み勤務表を変更せずExcel/);
  }finally{await h.close();}
 }
});

test('admin switches future provider explicitly and labels Gemini costs as estimates',async()=>{
 config.provider_id='claude';config.providers=[{id:'claude',label:'Claude Managed Agents',missing:[]},{id:'gemini',label:'Gemini Interactions API',missing:['GEMINI_API_KEY']}];
 const h=await mount({adminView:true});try{
  assert.equal(h.button('Claude Managed Agents（使用中）').getAttribute('aria-pressed'),'true');
  await h.click(h.button('Gemini Interactions API'));
  assert.equal(h.button('Gemini Interactions API（使用中）').getAttribute('aria-pressed'),'true');
  assert.deepEqual(h.calls.find(c=>c.url.endsWith('/provider')).body,{provider:'gemini'});
  assert.match(h.document.body.textContent,/Geminiの料金は報告トークン数/);
  assert.equal(h.calls.filter(c=>c.url.endsWith('/runs')&&c.method==='post').length,0);
 }finally{await h.close();delete config.providers;delete config.provider_id;}
});

test('lunch review shows saved food and actual equipment names before approval',async()=>{
 const initial={...makeRun('running'),provider:'gemini',task_id:'lunch_daily_bundle',domains:['school-lunch'],pending_question:null,
   lunch_review:[{'献立':'スープ','食材':'にんじん','作業':'洗浄','調理方法':'別々に調理','使用設備':'シンクA','開始':'08:00','終了':'08:15','担当':'担当A'},
                 {'献立':'スープ','食材':'じゃがいも','作業':'洗浄','調理方法':'別々に調理','使用設備':'シンクB','開始':'08:15','終了':'08:30','担当':'担当B'}],
   task_review:{id:'lunch-review',state:'awaiting_approval',summary:'当日の実績を確認',actions:[],evidence:[{operation:'lunch_get_process',data:{internal:'内部工程を重複表示しない'}}]}};
 const h=await mount({initial});try{
  const review=h.document.querySelector('.review-panel');assert.match(review.textContent,/にんじん.*シンクA.*じゃがいも.*シンクB/);
  assert.doesNotMatch(review.textContent,/内部工程を重複表示しない/);
  await h.click(h.button('この内容で進める'));assert.equal(h.calls.find(c=>c.url.endsWith('/decision')).body.review_id,'lunch-review');
 }finally{await h.close();}
});


test('slow polling never overlaps requests and resumes after completion',async()=>{
 let hold=false,release;
 const gate=new Promise(resolve=>{release=resolve});
 const h=await mount({initial:makeRun(),beforeGet:async url=>{if(hold&&url===base+'/runs/r1')await gate;}});
 try{
  hold=true;
  const count=()=>h.calls.filter(x=>x.url===base+'/runs/r1').length;
  const before=count();
  await h.settle(async()=>{
   const first=h.tick();
   await Promise.resolve();
   await h.tick();
   assert.equal(count(),before+1);
   release();await first;
  });
  await h.poll();assert.equal(count(),before+2);
 }finally{release();await h.close();}
});


test('a failed progress read preserves the task and retries without resending commands',async()=>{
 let fail=false;
 const h=await mount({initial:makeRun(),beforeGet:async url=>{if(fail&&url===base+'/runs/r1')throw Error('timeout of 30000ms exceeded');}});
 try{
  fail=true;await h.poll();
  assert.match(h.document.body.textContent,/進捗を取得できませんでした/);
  assert.equal(h.document.querySelector('.assistant-error'),null);
  assert.ok(h.document.querySelector('.answer-panel'));
  assert.equal(h.calls.filter(c=>c.method==='post').length,0);
  assert.equal(h.calls.filter(c=>c.url===base+'/budget').length,0);
  fail=false;h.setRun({...h.run,status:'completed',pending_question:null});await h.poll();
  assert.match(h.document.body.textContent,/作業が完了しました/);
  assert.doesNotMatch(h.document.body.textContent,/進捗を取得できませんでした/);
  await h.click(h.button('別の作業を始める'));
  assert.doesNotMatch(h.document.body.textContent,/続きがある作業/);
  assert.match(h.document.querySelector('.history-row').textContent,/完了/);
 }finally{await h.close();}
});

test('admin usage read failure never discards the latest task status',async()=>{
 let fail=false;
 const h=await mount({initial:makeRun(),adminView:true,beforeGet:async url=>{if(fail&&url===base+'/budget')throw Error('unavailable');}});
 try{
  await h.click(h.document.querySelector('.history-row'));fail=true;
  h.setRun({...h.run,status:'completed',pending_question:null});await h.poll();
  assert.match(h.document.body.textContent,/作業が完了しました/);
  assert.match(h.document.body.textContent,/利用料金を取得できませんでした/);
  assert.equal(h.document.querySelector('.assistant-error'),null);
 }finally{await h.close();}
});


test('an accepted approval with a failed refresh is not reported as a failed command',async()=>{
 let fail=false;
 const initial={...makeRun('running'),pending_question:null,task_review:{id:'review-1',state:'awaiting_approval',summary:'確認済みの試験案',evidence:[],actions:[]}};
 const h=await mount({initial,beforeGet:async url=>{if(fail&&url===base+'/runs/r1')throw Error('timeout of 30000ms exceeded');}});
 try{
  fail=true;await h.click(h.button('この内容で進める'));
  assert.match(h.document.body.textContent,/進捗を取得できませんでした/);
  assert.equal(h.document.querySelector('.assistant-error'),null);
  assert.equal(h.calls.filter(c=>c.method==='post'&&c.url.endsWith('/decision')).length,1);
  fail=false;await h.poll();
  assert.match(h.document.body.textContent,/作業が完了しました/);
  assert.doesNotMatch(h.document.body.textContent,/進捗を取得できませんでした/);
  assert.equal(h.calls.filter(c=>c.method==='post'&&c.url.endsWith('/decision')).length,1);
 }finally{await h.close();}
});

test('pending FAX runs without selection targets render and retain stop and rollback controls',async()=>{
 const initial={...makeRun('running'),task_id:'hospital_pending_faxes',instruction:'未処理FAXを処理する',domains:['hospital'],task_inputs:{},pending_question:undefined};
 const h=await mount({adminView:true,initial});try{
  assert.match(h.document.body.textContent,/エージェントが作業を進めています/);
  assert.equal(h.document.querySelector('.context-strip'),null);
  assert.equal(h.button('作業を停止する').disabled,false);
  h.setRun({...initial,status:'waiting_input',pending_question:{id:'fax-q',role:'assistant',question_id:'fax-question',text:'原本を確認してください',options:['確認しました']}});
  await h.poll();assert.match(h.document.querySelector('.answer-panel').textContent,/原本を確認/);
  h.setRun({...initial,status:'completed'});await h.poll();assert.match(h.document.body.textContent,/作業が完了しました/);
  assert.equal(h.button('開始前に戻す').disabled,false);
 }finally{await h.close();}
});

test('explicit business reconciliation uses the control deadline without replaying approval',async()=>{
 const initial={...makeRun('running'),pending_question:undefined,business:{state:'checking'},events:[{id:'support',kind:'business_support',payload:{message:'保存済み結果を確認します'}}]};
 const h=await mount({adminView:true,initial,beforePost:async url=>url.endsWith('/reconcile-business') ? {data:{...initial,business:{state:'working'}}} : undefined});try{
  await h.click(h.button('業務結果を再照合する'));
  const calls=h.calls.filter(c=>c.method==='post');
  assert.equal(calls.length,1);
  assert.equal(calls[0].url,base+'/runs/r1/reconcile-business');
  assert.equal(calls[0].options.timeout,300000);
  assert.equal(calls.some(c=>/\/(decision|resume)$/.test(c.url)),false);
 }finally{await h.close();}
});

test('stop uses a control deadline and stopping never promises business progress',async()=>{
 const h=await mount({adminView:true,initial:makeRun('running'),beforePost:async url=>url.endsWith('/stop') ? {data:makeRun('stopping')} : undefined});try{
  await h.click(h.button('作業を停止する'));
  assert.equal(h.calls.find(c=>c.url.endsWith('/stop')).options.timeout,300000);
  h.setRun({...h.run,status:'stopping'});await h.poll();
  assert.match(h.document.body.textContent,/作業の停止を確認しています/);
  assert.match(h.document.body.textContent,/追加の業務書込みを停止しました/);
  assert.doesNotMatch(h.document.body.textContent,/エージェントが作業を進めています/);
 }finally{await h.close();}
});

test('restored request can start another task while remote cost uncertainty remains visible',async()=>{
 const h=await mount({initial:{...makeRun('rollback_stop_pending'),spent:10,reserved:290}});try{
  assert.doesNotMatch(h.document.body.textContent,/接続先の停止確認中/);assert.equal(h.run.status,'rollback_stop_pending');
  assert.equal(h.document.querySelector('.work-controls'),null);
  await h.click(h.button('別の作業を始める'));
  assert.match(h.document.body.textContent,/どの作業を行いますか/);
  assert.equal(h.calls.filter(c=>c.method==='post').length,0);
 }finally{await h.close();}
});

test('uncertain approval is reconciled by polling without a second submission or false failure',async()=>{
 const initial={...makeRun('running'),pending_question:null,task_review:{id:'review-unknown',state:'awaiting_approval',summary:'確認',evidence:[],actions:[]}};
 const h=await mount({initial,beforePost:async url=>{if(url.endsWith('/decision'))throw Object.assign(new Error('timeout'),{code:'ECONNABORTED'});}});
 try{
  await h.click(h.button('この内容で進める'));
  assert.match(h.document.body.textContent,/同じ操作は再送していません/);
  assert.equal(h.document.querySelector('.assistant-error'),null);
  assert.equal(h.button('この内容で進める').disabled,true);
  assert.equal(h.document.querySelector('.work-controls'),null);
  assert.equal(h.calls.find(c=>c.url.endsWith('/decision')).options.timeout,300000);
  h.setRun({...initial,status:'completed',task_review:{...initial.task_review,state:'approved'}});await h.poll();
  assert.doesNotMatch(h.document.body.textContent,/同じ操作は再送/);
  assert.match(h.document.body.textContent,/作業が完了しました/);
  assert.equal(h.calls.filter(c=>c.method==='post'&&c.url.endsWith('/decision')).length,1);
 }finally{await h.close();}
});

test('FAX approval timeout preserves its review identity and clears only after saved decision',async()=>{
 const fax={fax_id:'fax1',state:'awaiting_approval',snapshot:{name:'synthetic.pdf',facility:'合成施設',week:'合成試験週'},review:{id:'fax-review',summary:'原本照合済み',sheet:{fields:['数量'],rows:[[20]]},original:{id:'original',name:'synthetic.pdf'}}};
 const initial={...makeRun('running'),task_id:'hospital_pending_faxes',domains:['hospital'],task_inputs:{},pending_question:null,fax_items:[fax]};
 const h=await mount({initial,beforePost:async url=>{if(url.endsWith('/decision'))throw {response:{status:503}};}});
 try{
  await h.click(h.button('この内容で確定へ進む'));
  assert.equal(h.button('この内容で確定へ進む').disabled,true);
  assert.equal(h.document.querySelector('.assistant-error'),null);
  assert.equal(h.calls.find(c=>c.url.endsWith('/decision')).body.review_id,'fax-review');
  h.setRun({...initial,fax_items:[{...fax,state:'approved',decision:{approve:true}}]});await h.poll();
  assert.doesNotMatch(h.document.body.textContent,/同じ操作は再送/);
  assert.equal(h.calls.filter(c=>c.method==='post'&&c.url.endsWith('/decision')).length,1);
 }finally{await h.close();}
});

test('a rejected approval remains editable and is not labelled as an unknown outcome',async()=>{
 const initial={...makeRun('running'),pending_question:null,task_review:{id:'review-rejected',state:'awaiting_approval',summary:'確認',evidence:[],actions:[]}};
 const h=await mount({initial,beforePost:async url=>{if(url.endsWith('/decision'))throw {response:{status:422,data:{detail:'食数を確認してください'}}};}});
 try{
  await h.click(h.button('この内容で進める'));assert.match(h.document.querySelector('.assistant-error').textContent,/食数を確認/);
  assert.equal(h.button('この内容で進める').disabled,false);assert.doesNotMatch(h.document.body.textContent,/同じ操作は再送/);
 }finally{await h.close();}
});

test('stop stays available during an in-flight answer without clearing other outstanding work',async()=>{
 let release;
 const h=await mount({adminView:true,initial:makeRun(),beforePost:async url=>{if(url.endsWith('/reply')){await new Promise(r=>release=r);return {data:{}};}}});
 try{
  await h.click(h.button('登録内容で進める'));assert.equal(h.button('作業を停止する').disabled,false);
  await h.click(h.button('作業を停止する'));assert.match(h.document.body.textContent,/作業を停止しました/);
  assert.equal(h.button('開始前に戻す').disabled,false);
  release();await h.settle();assert.match(h.document.body.textContent,/作業を停止しました/);
  assert.equal(h.calls.filter(c=>c.url.endsWith('/reply')).length,1);assert.equal(h.calls.filter(c=>c.url.endsWith('/stop')).length,1);
 }finally{if(release)release();await h.close();}
});

test('artifact retrieval uses the business deadline',async()=>{
 const h=await mount({initial:{...makeRun('completed'),artifacts:[{id:'a1',name:'帳票.xlsx',size:100}]}});
 try{
  h.document.defaultView.HTMLAnchorElement.prototype.click=()=>{};
  await h.click(h.button('翌月のシフト案を作るシフト完了'));
  await h.click(h.button('ダウンロード'));
  assert.equal(h.calls.find(c=>c.url.endsWith('/artifacts/a1')).options.timeout,300000);
 }finally{await h.close();}
});


test('unknown answer is reconciled without resending while stop remains usable',async()=>{
 const initial=makeRun();
 const h=await mount({initial,beforePost:async url=>{if(url.endsWith('/reply'))throw {response:{status:503}};}});
 try{
  await h.click(h.button('登録内容で進める'));
  assert.match(h.document.body.textContent,/同じ回答は再送していません/);
  assert.equal(h.document.querySelector('.assistant-error'),null);
  assert.equal(h.button('登録内容で進める').disabled,true);
  assert.equal(h.button('回答して続ける').disabled,true);
  assert.equal(h.document.querySelector('.work-controls'),null);
  h.setRun({...initial,pending_question:{...initial.pending_question,question_id:'question-2',text:'次の確認',options:['次の回答']}});await h.poll();
  assert.doesNotMatch(h.document.body.textContent,/同じ回答は再送/);
  assert.equal(h.button('次の回答').disabled,false);
  assert.equal(h.calls.filter(c=>c.method==='post'&&c.url.endsWith('/reply')).length,1);
 }finally{await h.close();}
});


test('accepted creation with a lost response opens only its exact request key without resending',async()=>{
 const h=await mount({beforePost:async(url,body)=>{if(url===base+'/runs'){h.setRun({...makeRun(),request_key:body.request_key});throw {response:{status:503}};}}});
 try{
  await h.click([...h.document.querySelectorAll('.assistant-task')].find(b=>b.textContent.includes('未処理FAX')));
  await h.wait(()=>!h.button('この内容で始める').disabled);await h.click(h.button('この内容で始める'));
  assert.equal(h.document.querySelector('.assistant-error'),null);
  assert.ok(h.document.querySelector('.active-work'));
  assert.match(h.document.body.textContent,/登録内容で作成しますか/);
  assert.equal(h.calls.filter(c=>c.method==='post'&&c.url===base+'/runs').length,1);
 }finally{await h.close();}
});

test('unknown creation waits for its exact request in history and never adopts another run',async()=>{
 let key;
 const h=await mount({beforePost:async(url,body)=>{if(url===base+'/runs'){key=body.request_key;throw new Error('timeout');}}});
 try{
  h.setRun({...makeRun(),id:'other',request_key:'other-request'});
  await h.click([...h.document.querySelectorAll('.assistant-task')].find(b=>b.textContent.includes('未処理FAX')));
  await h.wait(()=>!h.button('この内容で始める').disabled);await h.click(h.button('この内容で始める'));
  assert.match(h.document.body.textContent,/同じ依頼は再送していません/);
  assert.equal(h.document.querySelector('.active-work'),null);
  assert.equal(h.button('この内容で始める').disabled,true);
  h.setRun({...makeRun(),request_key:key});await h.poll(5000);
  assert.ok(h.document.querySelector('.active-work'));
  assert.equal(h.document.querySelector('.assistant-error'),null);
  assert.equal(h.calls.filter(c=>c.method==='post'&&c.url===base+'/runs').length,1);
 }finally{await h.close();}
});

test('known creation rejection is displayed and does not enter unknown-outcome polling',async()=>{
 const h=await mount({beforePost:async url=>{if(url===base+'/runs')throw {response:{status:409,data:{detail:'確認待ちの依頼があります'}}};}});
 try{
  await h.click([...h.document.querySelectorAll('.assistant-task')].find(b=>b.textContent.includes('未処理FAX')));
  await h.wait(()=>!h.button('この内容で始める').disabled);await h.click(h.button('この内容で始める'));
  assert.match(h.document.querySelector('.assistant-error').textContent,/確認待ちの依頼/);
  assert.doesNotMatch(h.document.body.textContent,/受付を確認しています/);
  assert.equal(h.button('この内容で始める').disabled,false);
 }finally{await h.close();}
});


test('FAX blank confirmation is an explicit correction, not approval or zero',async()=>{
 const sheet={header:['日付','食事','献立','変更①'],fields:['date_mmdd','daypart','menu','qty.change_1_x'],rows:[['01/08','昼','白菜','']],
   quantity_ocr_review:[{row_index:0,col_index:3,raw_text:'-',confirmed_blank:false}]};
 const fax={fax_id:'fax1',state:'awaiting_approval',snapshot:{name:'FAX',facility:'施設',week:'週'},
   review:{id:'review',summary:'照合',sheet,original:{id:'artifact',name:'FAX.pdf'}}};
 const initial={...makeRun('running'),task_id:'hospital_pending_faxes',domains:['hospital'],task_inputs:{},pending_question:null,fax_items:[fax]};
 const h=await mount({initial,beforePost:async url=>{
  if(url.endsWith('/decision')){
   const confirmed={...sheet,quantity_ocr_review:[{...sheet.quantity_ocr_review[0],confirmed_blank:true}]};
   h.setRun({...initial,fax_items:[{...fax,review:{...fax.review,id:'checked',sheet:confirmed}}]});
   return {data:{ok:true}};
  }
 }});
 try{
  assert.ok(h.button('この内容で確定へ進む').disabled);
  await h.click(h.document.querySelector('[name="blank-0-3"]'));
  await h.click(h.button('確認案に訂正を反映'));
  assert.deepEqual(h.calls.filter(c=>c.url.endsWith('/decision')).map(c=>c.body),[
   {review_id:'review',approve:false,cell_edits:[{date_mmdd:'01/08',daypart:'昼',menu:'白菜',field:'qty.change_1_x',value:'',confirm_blank:'true'}]}]);
  assert.match(h.document.body.textContent,/空欄確認済み/);
  assert.equal(h.button('この内容で確定へ進む').disabled,false);
 }finally{await h.close();}
});

for(const paused of [false,true])test('operator edits a FAX cell without requesting AI or approving the order; paused='+paused,async()=>{
 const sheet={header:['日付','食事','献立','常食'],fields:['date_mmdd','daypart','menu','qty.regular'],rows:[['01/08','昼','白菜','20']]};
 const fax={fax_id:'fax1',state:paused?'needs_correction':'awaiting_approval',snapshot:{name:'FAX',facility:'施設',week:'週'},
   review:{id:'original-review',summary:'照合',sheet,original:{id:'artifact',name:'FAX.pdf'}}};
 const initial={...makeRun(paused?'budget_reached':'running'),task_id:'hospital_pending_faxes',domains:['hospital'],task_inputs:{},pending_question:null,fax_items:[fax],
   ...(paused?{business:{state:'budget_paused',title:'AI利用上限',message:'保存済み',next_action:'reconcile'}}:{})};
 const h=await mount({initial,beforePost:async(url)=>{
  if(url.endsWith('/faxes/fax1/decision')){
   h.setRun({...initial,fax_items:[{...fax,state:'awaiting_approval',review:{...fax.review,id:'new-review',sheet:{...sheet,rows:[['01/08','昼','白菜','18']]}}}]});
   return {data:{ok:true}};
  }
 }});
 try{
  const input=h.document.querySelector('[name="cell-0-3"]');
  assert.equal(input.value,'20');
  assert.equal(h.button('確認案に訂正を反映').disabled,true);
  if(!paused)assert.equal(h.button('この内容で確定へ進む').disabled,false);
  await h.change(input,'18');
  if(!paused)assert.equal(h.button('この内容で確定へ進む').disabled,true);
  assert.equal(h.calls.filter(call=>call.method==='post').length,0);
  await h.click(h.button('確認案に訂正を反映'));
  assert.deepEqual(h.calls.filter(call=>call.url.endsWith('/decision')).map(call=>call.body),[
   {review_id:'original-review',approve:false,cell_edits:[{date_mmdd:'01/08',daypart:'昼',menu:'白菜',field:'qty.regular',value:'18'}]},
  ]);
  assert.equal(h.document.querySelector('[name="cell-0-3"]').value,'18');
  assert.equal(h.button('この内容で確定へ進む').disabled,false);
 }finally{await h.close();}
});

test('closing one FAX preview does not discard its unsaved edits or close the next preview',async()=>{
 const fax=(id,state)=>({fax_id:id,state,snapshot:{name:id,facility:'施設',week:'週'},
  review:{id:'review-'+id,summary:'照合',sheet:{fields:['qty.regular'],rows:[['20']]},original:{id:'artifact'}}});
 const h=await mount({initial:{...makeRun('running'),task_id:'hospital_pending_faxes',domains:['hospital'],
  pending_question:null,fax_items:[fax('FAX1','awaiting_approval'),fax('FAX2','approved')]}});
 try{
  const [first,second]=h.document.querySelectorAll('.fax-item');
  await h.change(first.querySelector('input'),'21');
  const hide=[...first.querySelectorAll('button')].find(b=>b.textContent==='原本プレビューを閉じる');
  await h.click(hide);
  assert.equal(first.querySelector('.fax-preview'),null);
  assert.ok(second.querySelector('.fax-preview'));
  assert.equal(second.querySelector('form input'),null);
  assert.equal(first.querySelector('input').value,'21');
  await h.click(h.button('取り消す'));
  await h.click(h.button('原本と照合して直接訂正'));
  assert.equal(first.querySelector('input').value,'20');
  assert.equal(h.calls.filter(call=>call.method==='post').length,0);
 }finally{await h.close();}
});

test('monthly budget rejection shows the live allocation and says work did not start',async()=>{
 const budget={monthly_cents:1000,spent_cents:713,reserved_cents:287,available_cents:0,requested_cents:300};
 const h=await mount({beforePost:async url=>{if(url===base+'/runs')throw {response:{status:409,data:{code:'monthly_budget_unavailable',budget}}};}});
 try{
  await h.click([...h.document.querySelectorAll('.assistant-task')].find(b=>b.textContent.includes('未処理FAX')));
  await h.wait(()=>!h.button('この内容で始める').disabled);
  await h.click(h.button('この内容で始める'));
  const alert=h.document.querySelector('.assistant-error').textContent;
  assert.match(alert,/依頼を開始していません/);
  for(const value of ['$3.00','$0.00','$10.00','$7.13','$2.87'])assert.ok(alert.includes(value));
  assert.doesNotMatch(h.document.body.textContent,/受付を確認しています/);
 }finally{await h.close();}
});

test('creation reconciliation never overlaps a slow initial history lookup with polling',async()=>{
 let created=false,release,reads=0;
 const h=await mount({beforeGet:async url=>{if(created&&url===base+'/run-lookup'){reads++;await new Promise(r=>release=r);}},beforePost:async(url,body)=>{if(url===base+'/runs'){created=true;h.setRun({...makeRun(),request_key:body.request_key});throw new Error('timeout');}}});
 try{
  await h.click([...h.document.querySelectorAll('.assistant-task')].find(b=>b.textContent.includes('未処理FAX')));
  await h.wait(()=>!h.button('この内容で始める').disabled);await h.click(h.button('この内容で始める'));
  assert.equal(reads,1);
  await h.poll(5000);await h.poll(5000);assert.equal(reads,1);
  created=false;release();await h.wait(()=>h.document.querySelector('.active-work'));
  assert.equal(h.calls.filter(c=>c.method==='post'&&c.url===base+'/runs').length,1);
 }finally{if(release)release();await h.close();}
});


test('initial transient read failure recovers without any business replay or manual reload',async()=>{
 let fail=true;
 const h=await mount({beforeGet:async url=>{if(url===base+'/config'&&fail)throw {response:{status:503}};}});
 try{
  assert.match(h.document.body.textContent,/作業一覧を再確認しています/);
  assert.equal(h.document.querySelector('.assistant-error'),null);
  assert.equal(h.document.querySelectorAll('.assistant-task').length,0);
  fail=false;await h.retryLoad();
  assert.equal(h.document.querySelectorAll('.assistant-task').length,tasks.length);
  assert.doesNotMatch(h.document.body.textContent,/作業一覧を再確認しています/);
  assert.equal(h.calls.filter(c=>c.method==='post').length,0);
 }finally{await h.close();}
});

test('known initial access rejection is shown without retrying authorization failures',async()=>{
 const h=await mount({beforeGet:async url=>{if(url===base+'/config')throw {response:{status:403,data:{detail:'試用担当者だけが利用できます'}}};}});
 try{
  assert.match(h.document.querySelector('.assistant-error').textContent,/病院注文.*管理者に利用権限/);
  assert.doesNotMatch(h.document.body.textContent,/作業項目を読み込んでいます/);
  assert.ok(h.button('作業一覧を再読み込み'));
  assert.doesNotMatch(h.document.body.textContent,/作業一覧を再確認しています/);
  assert.equal(h.calls.filter(c=>c.method==='post').length,0);
 }finally{await h.close();}
});

test('all twelve entries propose business targets while keeping alternative calendar and individual choices',async()=>{
 for(const task of tasks){
  const h=await mount({targets:async(url,body)=>{
   const school=task.domain==='school-lunch';
   const day='2026-11-02';const month=body.inputs.month||'2026-11';
   const keys=task.target_kind==='month'?[month]:task.target_kind==='school'?['8']:['one'];
   return {selection_id:'all12-'+task.id,inputs:{month,absence_date:body.inputs.absence_date||day,...body.inputs},schools:school?[{id:8,name:'合成学校'}]:[],layouts:[],choices:keys.map(key=>({key,label:school?'合成学校':'登録済みの業務対象',data:{id:8,service_date:day}})),month_choices:[{month,label:month+'の作業',reason:'登録済み献立・勤務条件を確認します'}],work_days:task.date?[{service_date:day,menu_names:['合成献立'],menu_count:1,reason:'工程表が未作成です',missing:['作業工程表']}]:[],absence_days:task.id==='shift_absence'?[{date:day,label:'今日（11/02）'},{date:'2026-11-03',label:'明日（11/03）'}]:[],batches:['fax','order','candidate','confirmed_candidate'].includes(task.target_kind)?[{label:'登録済みの対象をまとめて処理',keys,reason:'内容を確認してから進めます'}]:[]};
  }});
  try{
   await h.click([...h.document.querySelectorAll('.assistant-task')].find(button=>button.textContent.includes(task.label)));
   await h.wait(()=>!h.document.body.textContent.includes('登録済みの対象を確認しています'));
   await h.wait(()=>h.calls.some(call=>call.url.endsWith('/target-lookups')));
   await h.wait(()=>!h.document.querySelector('.retry-targets').disabled);
   if(task.domain==='school-lunch'){
    await h.click(h.document.querySelector('input[name=school]'));
    await h.wait(()=>h.calls.filter(call=>call.url.endsWith('/target-lookups')).length===2);
    await h.wait(()=>!h.document.querySelector('.retry-targets').disabled);
    if(task.date){assert.ok(h.document.querySelector('input[type=date]'));await h.click([...h.document.querySelectorAll('.work-day-proposals button')].find(button=>button.textContent.includes('合成献立')));}
    else assert.ok(h.document.querySelector('input[type=month]'));
   } else if(task.id==='shift_absence'){
    assert.equal(h.document.querySelector('input[type=month]'),null);
    assert.ok(h.document.querySelector('input[type=date]'));
    assert.ok(h.button('今日（11/02）'));assert.equal(h.document.querySelector('input[name=target]').type,'radio');await h.click(h.document.querySelector('input[name=target]'));
   } else if(['fax','order','candidate','confirmed_candidate'].includes(task.target_kind)){
    await h.click([...h.document.querySelectorAll('.work-day-proposals button')].find(button=>button.querySelector('strong')?.textContent==='登録済みの対象をまとめて処理'));assert.ok(h.document.querySelector('input[name=target]'));
   }
   if(task.target_kind==='month')assert.equal(h.document.querySelector('input[name=target]'),null);
   assert.equal(h.button('この内容で始める').disabled,false,task.id);
   assert.equal(h.document.querySelector('.assistant-error'),null,task.id);
  }finally{await h.close();}
 }
});

test('absence chooses exactly one staff member and sends the latest selection',async()=>{
 const h=await mount({targets:async(url,body)=>({selection_id:'absence-selection',inputs:{month:'2026-11',absence_date:'2026-11-02'},month_choices:[],absence_days:[{date:'2026-11-02',label:'今日（11/02）'}],schools:[],layouts:[],choices:[{key:'staff-A',label:'合成職員A',data:{}},{key:'staff-B',label:'合成職員B',data:{}}]})});
 try{
  await h.click([...h.document.querySelectorAll('.assistant-task')].find(button=>button.textContent.includes('急な欠勤時')));
  await h.wait(()=>h.document.querySelectorAll('input[name=target]').length===2);
  const inputs=[...h.document.querySelectorAll('input[name=target]')];
  await h.click(inputs[0]);await h.click(inputs[1]);
  assert.equal(inputs[0].checked,false);assert.equal(inputs[1].checked,true);
  await h.click(h.button('この内容で始める'));
  assert.deepEqual(h.calls.find(call=>call.url===base+'/runs'&&call.method==='post').body.target_keys,['staff-B']);
 }finally{await h.close();}
});

test('direct FAX start requires consent and submits the displayed batch identity', async () => {
 const h = await mount({beforeGet: async url => url === base+'/config' ? {data:{...config,direct:true,preparation:{hospital_pending_faxes:"未処理FAXのOCRを開始します。"}}} : undefined});
 try {
  await h.click([...h.document.querySelectorAll('.assistant-task')].find(b=>b.textContent.includes('未処理FAX')));
  await h.wait(()=>!h.button('この内容で始める').disabled);
  const creates=()=>h.calls.filter(x=>x.method==='post' && x.url===base+'/runs');
  const prompts=[];
  h.document.defaultView.confirm = message => {prompts.push(message);return false;};
  await h.click(h.button('この内容で始める'));
  assert.equal(creates().length,0);
  assert.match(prompts[0],/通常業務のデータ/);
  h.document.defaultView.confirm = () => true;
  await h.click(h.button('この内容で始める'));
  assert.equal(creates().length,1);
  assert.equal(creates()[0].body.direct_approval.task,'hospital_pending_faxes');
  assert.equal(creates()[0].body.direct_approval.selection,'s1');
  assert.match(prompts[0],/未処理FAXのOCRを開始/);
  assert.equal(creates()[0].body.pending_selection,'s1');
 } finally {await h.close();}
});

test('staging history shows every status and removes only confirmed stops and finished runs', async()=>{
 let items=['stopped','failed','running','rollback_stop_pending','completed','rolled_back'].map((status,i)=>({
  ...makeRun(status),id:'h'+i,instruction:'履歴'+i,reserved:i===5?1:0
 }));
 const sent=[];
 const h=await mount({openInitial:false, beforeGet:async url=>{
  if(url.endsWith('/config'))return {data:{...config,history_cleanup:true}};
  if(url.endsWith('/run-history'))return {data:{items,next:null}};
 },beforePost:async(url,body)=>{
  if(url.endsWith('/h2/stop'))return {data:{...items[2],status:'stopped'}};
  if(url.endsWith('/h3/stop'))return {data:items[3]};
  if(!url.endsWith('/run-history/remove'))return;
  sent.push(body.ids);items=items.filter(item=>!body.ids.includes(item.id));return {data:{removed:body.ids}};
 }});
 try{
  const buttons=()=>h.document.querySelectorAll('.history-panel button[aria-label$="を履歴から削除"]');
  assert.equal(buttons().length,6);
  await h.click(buttons()[0]);
  assert.ok(h.document.querySelector('dialog[open]'));
  await h.click(h.button('キャンセル'));assert.equal(sent.length,0);
  await h.click(h.document.querySelector('.history-panel button.quiet'));
  await h.click(h.button('履歴から削除する'));
  assert.deepEqual(sent,[['h0','h1','h4','h5','h2']]);assert.equal(buttons().length,1);
  assert.match(h.document.body.textContent,/停止を確認できない1件/);
 }finally{await h.close();}
});

test('staging detail and history use the same right-hand delete action',async()=>{
 const h=await mount({initial:makeRun('completed'),beforeGet:async url=>{
  if(url.endsWith('/config'))return {data:{...config,history_cleanup:true}};
 }});
 try{
  await h.click(h.document.querySelector(".history-panel .history-row"));
  const heading=h.document.querySelector('.active-work .panel-heading.history-entry');
  const row=h.document.querySelector('.history-panel li.history-entry');
  for(const group of [heading,row]){
   assert.ok(group);
   assert.ok(group.lastElementChild.matches('button.history-delete'));
   assert.equal(group.lastElementChild.textContent,'削除');
   assert.match(group.lastElementChild.getAttribute('aria-label'),/履歴から削除$/);
  }
  assert.equal(h.document.querySelectorAll('.active-work .history-delete').length,1);
 }finally{await h.close();}
});

test('staging removal during a pending history refresh drops the confirmed row even when reload fails',async()=>{
 let reads=0,release;
 const initial=makeRun('completed');
 const h=await mount({initial,beforeGet:async url=>{
  if(url.endsWith('/config'))return {data:{...config,history_cleanup:true}};
  if(url.endsWith('/run-history')){
   if(++reads===2)await new Promise(resolve=>release=resolve);
   if(reads===3)throw Error('reload failed');
   return {data:{items:[initial],next:null}};
  }
 },beforePost:async(url,body)=>{
  if(url.endsWith('/run-history/remove'))return {data:{removed:body.ids}};
 }});
 try{
  await h.click(h.button('最新の依頼へ'));
  assert.equal(typeof release,'function');
  const button=h.document.querySelector('.history-panel .history-delete');
  assert.equal(button.disabled,false);
  await h.click(button);
  await h.click(h.button('履歴から削除する'));
  await h.settle(()=>release());
  assert.equal(h.document.querySelector('.history-panel .history-row'),null);
  assert.match(h.document.querySelector('dialog[open]').textContent,/1件削除しました/);
 }finally{await h.close();}
});

test('pending FAX counts only appear after discovery and retry clears the prior lookup error',async()=>{
 let count=0;
 const h=await mount({beforePost:async url=>{
  if(url.endsWith('/target-lookups') && ++count===1)return {data:{state:'failed',result:{message:'試用原本の版を確認してください'}}};
 }});
 try{
  await h.click([...h.document.querySelectorAll('.assistant-task')].find(b=>b.textContent.includes('未処理FAX')));
  await h.wait(()=>h.document.body.textContent.includes('試用原本の版を確認してください'));
  assert.doesNotMatch(h.document.body.textContent,/確認中件/);
  await h.click(h.button('対象を再読み込み'));
  await h.wait(()=>h.document.body.textContent.includes('未処理FAX 1件'));
  assert.doesNotMatch(h.document.body.textContent,/試用原本の版を確認してください/);
 }finally{await h.close();}
});

for (const recorded of [false,true]) test(`checking only shows a recorded answer receipt; recorded=${recorded}`,async()=>{
 const message=(recorded?'質問への回答を保存しました。':'')+'同じ依頼を再送せずにお待ちください。';
 const initial={...makeRun('reconciliation_required'),pending_question:null,
  business:{state:'checking',title:'処理結果を確認しています',message,next_action:'none'}};
 const h=await mount({initial});
 try {
  const work=h.document.querySelector('.active-work');
  assert.ok(work.querySelector('[role=status]').textContent.includes(message));
  assert.equal(work.textContent.includes('回答を保存しました'),recorded);
  assert.doesNotMatch(work.textContent,/保存されています|保持されています|承認の記録/);
  assert.equal(h.calls.filter(c=>c.method==='post').length,0);
 } finally {await h.close();}
});

test('a rejected request does not promise that input was saved',async()=>{
 const h=await mount({beforePost:async url=>{if(url===base+'/runs')throw {response:{status:409,data:{detail:'revision conflict'}}};}});
 try{
  await h.click([...h.document.querySelectorAll('.assistant-task')].find(b=>b.textContent.includes('未処理FAX')));
  await h.wait(()=>!h.button('この内容で始める').disabled);
  await h.click(h.button('この内容で始める'));
  const notice=h.document.querySelector('.assistant-error').textContent;
  assert.match(notice,/作業一覧で依頼の状態を確認/);
  assert.doesNotMatch(notice,/保存|保持|revision/);
 }finally{await h.close();}
});

for (const direct of [false,true]) test('FAX corrections point to the right data source direct='+direct,async()=>{
 const initial={...makeRun('running'),task_id:'hospital_pending_faxes',pending_question:null,
  business:{state:'checking',title:'注文の確定前に修正が必要です',message:'不足項目を確認してください。',next_action:'none',
   issues:[{kind:'garnish',target:'11/29 夕 小松菜',reason:'1人前数量・単位'},{kind:'quantity',target:'1行目 変更①',reason:'数量が未確定です'}]}};
 const h=await mount({initial,beforeGet:async url=>url===base+'/config'?{data:{...config,direct}}:undefined});
 try{
  const panel=h.document.querySelector('[aria-label="修正が必要な注文"]');
  assert.match(panel.textContent,/11\/29 夕 小松菜.*1人前数量・単位/);
  assert.match(panel.textContent,/1行目 変更①.*空欄を確認/);
  assert.match(panel.textContent,direct?/月次メニュー.*メニューマスター.*新規追加/:/通常のメニューは変更せず/);
  if(!direct)assert.equal(panel.querySelectorAll('a').length,0);
  assert.equal(h.calls.filter(c=>c.method==='post').length,0);
 }finally{await h.close();}
});

for(const direct of [false,true])test('register a missing garnish in the same request direct='+direct,async()=>{
 const initial={...makeRun('running'),task_id:'hospital_pending_faxes',pending_question:null,
  business:{state:'review',title:'修正',message:'不足',next_action:'correct',block_id:7,menu_names:['小松菜'],
  issues:[{kind:'garnish',target:'11/29 夕 小松菜',reason:'1人前数量・単位'}]}};
 const h=await mount({initial,beforeGet:async url=>url===base+'/config'?{data:{...config,direct}}:undefined,
  beforePost:async(url,body)=>{if(url.endsWith('/fax-menu-amount'))return {data:initial};}});
 try{
  const form=h.document.querySelector('[aria-label="修正が必要な注文"] form');
  assert.equal(form.elements.quantity.value,'');assert.equal(form.elements.unit.value,'');
  await h.change(form.elements.quantity,'30');await h.change(form.elements.unit,'g');
  await h.change(form.elements.reason,'試験献立表');
  await h.click(h.button(direct?'メニューマスターに登録して続行':'試用コピーに登録して続行'));
  const writes=h.calls.filter(c=>c.method==='post');
  assert.equal(writes.length,1);
  assert.equal(writes[0].url,base+'/runs/'+initial.id+'/fax-menu-amount');
  assert.deepEqual(writes[0].body,{name:'小松菜',quantity:30,unit:'g',reason:'試験献立表',provisional:!direct,block_id:7});
 }finally{await h.close();}
});
