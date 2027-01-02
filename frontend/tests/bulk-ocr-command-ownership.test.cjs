// Actual React/MUI page and production command code; synthetic HTTP, not OCR/stg proof.
const assert = require('node:assert/strict');
const test = require('node:test');
const { mount, transport, deferred } = require('./helpers/modernization-react-dom.cjs');

function state(orderId='A', status='running', patch={}) {
  return { order_id:orderId, revision:status==='done'?9:8, state:status==='done'?'ocr_completed':'ocr_running',
    source:'workflow_v2', blockers:[], headline:'OCR state',
    ocr_job:{ocr_job_id:'OCR-'+orderId,order_id:orderId,status,workflow_attempt_id:'attempt-'+orderId,
      workflow_completion_revision:status==='done'?9:8,error:null,error_message:null,error_detail:null},
    common_job_status:{domain:'hospital',jobId:'OCR-'+orderId,attemptIdentity:'attempt-'+orderId,
      state:status==='done'?'succeeded':status==='failed'?'failed':'running',sourceState:status,failure:null}, ...patch };
}
function accepted(id='A') { return {accepted:true,ocr_job_id:'OCR-'+id,workflow:state(id)}; }
async function setup(ids=['A']) {
  const http=transport(), probe={component:'OrdersPage',bindings:['weekGroups']};
  const rows=ids.map((id,index)=>({id,facility:'FAC1',week_value:'2026-06@2026-06-28~2026-07-04',
    document:'fixture:'+id,status:'要確認',received_at:`2026-10-19T00:00:0${9-index}`}));
  http.on('get','/auth/me',()=>({data:{role:'operator'}}));
  http.on('get','/facilities',()=>({data:{source:'canonical_json',revision:'fixture-revision',facilities:[{id:'FAC1',name:'Synthetic Facility'}]}}));
  http.on('get','/orders',()=>({data:{orders:rows,has_more:false,next_cursor:null}}));
  for(const id of ids){
    let reads=0;
    http.on('get',`/orders/${id}/workflow-v2`,()=>({data:++reads===1?{order_id:id,revision:7}:state(id,'done')}));
    http.on('post',`/orders/${id}/workflow-v2/ocr-runs`,()=>({data:accepted(id)}));
  }
  const ui=await mount('src/pages/orders/index.tsx',{api:http.api,route:'/orders',probe});
  await ui.waitFor(()=>probe.current.weekGroups.length===1,'actual week group');
  return {ui,http,probe};
}
const posts=http=>http.calls.filter(x=>x.method==='post');
// The list now hands off to the assistant. Test the standalone command independently.
function run(c, current=()=>true, controller=new AbortController()) {
  return c.ui.loader.load('src/services/bulkOcrCommand.ts').runBulkOcrOrder('A',current,controller.signal);
}
test('week handoff only navigates and never launches OCR on the list',async()=>{
  const c=await setup(['A','B']);
  try {
    const link=c.ui.document.querySelector('a[href^="/assistant?faxWeek="]');
    assert.equal(new URL(link.href,'http://localhost').searchParams.get('faxWeek'),'2026-06@2026-06-28~2026-07-04');
    assert.equal(c.ui.document.querySelectorAll('.order-card').length,2);
    assert.equal(c.ui.document.querySelector('.week-group-toggle'),null);
    assert.equal(c.ui.document.body.textContent.includes('OCR一括再実行'),false);
    await c.ui.click(link);await c.ui.click(link);
    assert.equal(posts(c.http).length,0);
    assert.equal(c.http.calls.some(x=>x.url.includes('workflow-v2')),false);
  }finally{await c.ui.close();}
});
test('command uses exact revision and identity',async()=>{
  const c=await setup();
  try{await run(c);assert.equal(posts(c.http).length,1);
    assert.equal(posts(c.http)[0].config.headers['If-Match'],'7');
    assert.deepEqual(posts(c.http)[0].body,{mode:'hakodate',stale_action:'retry'});
  }finally{await c.ui.close();}
});

for(const [name,mutate] of [
  ['failed',s=>{s.state='ocr_failed';s.ocr_job.status='failed';s.common_job_status.state='failed';s.common_job_status.sourceState='failed';}],
  ['OCR blocked',s=>{s.state='ocr_blocked';s.blockers=['ocr_result_required'];}],
  ['upstream template changed',s=>{s.state='template_version_mismatch';s.blockers=['template_version_mismatch'];}],
  ['another order',s=>{s.order_id='foreign';}],
  ['another job',s=>{s.ocr_job.ocr_job_id='foreign';}],
  ['old attempt',s=>{s.ocr_job.workflow_attempt_id='old';}],
  ['native instead of workflow attempt',s=>{s.ocr_job.native_ingest={mode:'hakodate',execution_id:'native'};}],
  ['missing job',s=>{s.ocr_job=null;}],
  ['missing common status',s=>{s.common_job_status=null;}],
  ['common foreign attempt',s=>{s.common_job_status.attemptIdentity='old';}],
  ['common foreign job',s=>{s.common_job_status.jobId='old';}],
  ['common not succeeded',s=>{s.common_job_status.state=null;}],
  ['future completion revision',s=>{s.ocr_job.workflow_completion_revision=100;}],
  ['old response revision',s=>{s.revision=7;}],
  ['missing completion revision',s=>{delete s.ocr_job.workflow_completion_revision;}],
  ['job error with done',s=>{s.ocr_job.error='persist_failed';}],
  ['common failure with done',s=>{s.common_job_status.failure={message:'failed'};}],
  ['unknown raw status',s=>{s.ocr_job.status='mystery';s.common_job_status.sourceState='mystery';}],
]) test(`actual handler rejects ${name}, never counts completion or retries`,async()=>{
  const c=await setup();let reads=0;const invalid=state('A','done');mutate(invalid);
  c.http.on('get','/orders/A/workflow-v2',()=>({data:++reads===1?{order_id:'A',revision:7}:invalid}));
  try {await assert.rejects(run(c));assert.equal(posts(c.http).length,1);}
  finally {await c.ui.close();}
});

for(const initial of [{order_id:'A'}, {order_id:'B',revision:7}, {order_id:'A',revision:'7'},
  {order_id:'A',revision:-1}, {order_id:'A',revision:0,state:'ocr_completed',source:'workflow_v2'},
  {order_id:'A',revision:0,state:'not_initialized',source:'wrong'}]) {
  test(`bad initial revision/order blocks POST ${JSON.stringify(initial)}`,async()=>{
    const c=await setup();c.http.on('get','/orders/A/workflow-v2',()=>({data:initial}));
    try {await assert.rejects(run(c));assert.equal(posts(c.http).length,0);}
    finally {await c.ui.close();}
  });
}

test('explicit bootstrap zero uses If-Match 0 without guessed revision',async()=>{
  const c=await setup();let reads=0;
  c.http.on('get','/orders/A/workflow-v2',()=>({data:++reads===1?{order_id:'A',revision:0,state:'not_initialized',source:'workflow_v2_projection'}:state('A','done')}));
  try {await run(c);assert.equal(posts(c.http)[0].config.headers['If-Match'],'0');}
  finally {await c.ui.close();}
});

for(const [name,mutate] of [
  ['missing acknowledgement',a=>{a.accepted=false;}],
  ['missing accepted attempt',a=>{delete a.workflow.ocr_job.workflow_attempt_id;}],
  ['accepted foreign order',a=>{a.workflow.order_id='foreign';}],
  ['top/nested ID disagreement',a=>{a.ocr_job_id='foreign';}],
  ['missing accepted revision',a=>{delete a.workflow.revision;}],
])test(`invalid accepted response ${name} cannot poll or count`,async()=>{
  const c=await setup();const ack=accepted();mutate(ack);
  c.http.on('post','/orders/A/workflow-v2/ocr-runs',()=>({data:ack}));
  try {await assert.rejects(run(c));assert.equal(c.http.calls.filter(x=>x.url==='/orders/A/workflow-v2').length,1);assert.equal(posts(c.http).length,1);}
  finally{await c.ui.close();}
});

for(const lane of ['read','post','poll'])for(const kind of ['session','abort'])test(kind+' invalidates '+lane,async()=>{
  const c=await setup(), pending=deferred(), controller=new AbortController();
  let reads=0,current=true;
  c.http.on('get','/orders/A/workflow-v2',()=>++reads===1?(lane==='read'?pending.promise:{data:{order_id:'A',revision:7}}):pending.promise);
  if(lane==='post')c.http.on('post','/orders/A/workflow-v2/ocr-runs',()=>pending.promise);
  try{
    const result=assert.rejects(run(c,()=>current,controller));
    await c.ui.waitFor(()=>lane==='read'?reads===1:lane==='post'?posts(c.http).length===1:reads===2);
    if(kind==='session')current=false;else controller.abort();
    pending.resolve({data:lane==='post'?accepted():lane==='poll'?state('A','done'):{order_id:'A',revision:7}});
    await result;
    assert.equal(posts(c.http).length,lane==='read'?0:1);
  }finally{await c.ui.close();}
});

for(const status of [409,428,503])test('no retry after HTTP '+status,async()=>{
  const c=await setup();
  c.http.on('post','/orders/A/workflow-v2/ocr-runs',()=>{throw {response:{status}};});
  try{await assert.rejects(run(c));assert.equal(posts(c.http).length,1);}
  finally{await c.ui.close();}
});

test('downstream manual selection/sheet blocker does not relabel successful OCR as failure',async()=>{
  const c=await setup();let reads=0;const done=state('A','done',{state:'saved_sheet_required',blockers:['saved_sheet_required']});
  c.http.on('get','/orders/A/workflow-v2',()=>({data:++reads===1?{order_id:'A',revision:7}:done}));
  try{await run(c);assert.equal(posts(c.http).length,1);}
  finally{await c.ui.close();}
});

test('explicit accepted current attempt may be the same as initial, never inferred from time',async()=>{
  const c=await setup();let reads=0;const ack=accepted();ack.workflow.revision=8;
  c.http.on('get','/orders/A/workflow-v2',()=>({data:++reads===1?state('A'):state('A','done')}));
  c.http.on('post','/orders/A/workflow-v2/ocr-runs',()=>({data:ack}));
  try{await run(c);assert.equal(posts(c.http)[0].config.headers['If-Match'],'8');}
  finally{await c.ui.close();}
});

test('completed native intake before a workflow acknowledgement does not block rerun',async()=>{
  const c=await setup();let reads=0;const before=state('A','done');before.revision=7;before.ocr_job.workflow_attempt_id=null;
  before.ocr_job.native_ingest={mode:'hakodate',execution_id:'original-native',intake_protocol:'native_ingest_v2'};
  c.http.on('get','/orders/A/workflow-v2',()=>({data:++reads===1?before:state('A','done')}));
  try{await run(c);}
  finally{await c.ui.close();}
});

test('20-minute limit produces failure, not late completion',async()=>{
  const c=await setup();const realNow=Date.now;let now=realNow(),reads=0;
  c.http.on('get','/orders/A/workflow-v2',()=>{if(++reads===1)return {data:{order_id:'A',revision:7}};now+=20*60*1000;return {data:state('A','done')};});
  try{Date.now=()=>now;await assert.rejects(run(c),/タイムアウト/);}
  finally{Date.now=realNow;await c.ui.close();}
});
