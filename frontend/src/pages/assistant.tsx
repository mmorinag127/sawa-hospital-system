import { Fragment, FormEvent, useEffect, useRef, useState } from "react";
import Link from "next/link";
import { apiClient } from "../services/apiClient";
import type { AxiosRequestConfig } from "axios";
import DrawingQuestion, {QuestionMap} from "../components/assistant/DrawingQuestion";
import ResultView from "../components/assistant/ResultView";
import {businessProgress, businessLabels, type BusinessProgress} from "../components/assistant/BusinessProgress";
import ShiftReview, {ShiftReviewData} from "../components/assistant/ShiftReview";
import {mergeAssistantHistory,type AssistantEventPage} from "../services/assistantProgress";
import useAssistantHistory, {type AssistantRunSummary} from "../features/assistant/useAssistantHistory";
import RunEventHistory from "../components/assistant/RunEventHistory";
import FaxSourcePreview from "../components/assistant/FaxSourcePreview";

const BUSINESS_TIMEOUT = 300000;
const terminalRun = (status: string) => ["completed", "rolled_back", "stopped", "failed"].includes(status);
function toggleFaxFlag(keys: Set<string>, key: string, value: boolean) {
  if (keys.has(key) === value) return keys;
  const next = new Set(keys);
  if (value) next.add(key); else next.delete(key);
  return next;
}
const assistantApi = {
  post<T=any>(url:string,data?:unknown,options?:AxiosRequestConfig) {
    const business=/^\/assistant-trial\/runs\/[^/]+\/(?:(?:reply|decision|resume|stop|rollback|refresh-usage|reconcile-business|resume-fax-review|fax-menu-amount|trial-menu-amount|trial-area-names|trial-invoice-columns)|faxes\/[^/]+\/decision)$/.test(url);
    return apiClient.post<T>(url,data,business ? {...options,timeout:BUSINESS_TIMEOUT} : options);
  },
};

type Task = { requires_agent?:boolean; id: string; domain: string; label: string; description: string; steps: string[]; target_kind?: string; month?: boolean; date?:boolean; default_month?: string };
type Fax = { fax_id: string; state: string; snapshot: { name: string; facility: string; week: string }; decision?: { message: string }; review?: { id: string; summary: string; selected_ocr_result_id?: string; sheet: { quantity_ocr_review?: {row_index:number;col_index:number;raw_text:string;confirmed_blank?:boolean}[]; header?: any[]; fields?: any[]; rows?: any[][]; selected_ocr_result_id?: string; base_evidence_run_id?: string }; original: { id: string; name: string }; quantity_review?: {cell_issues:{row_index:number;column_index:number}[]} } };
type Selection = { hospital_source?:HospitalSource; inputs?:Record<string,any>; month_choices?:{month:string;label:string;reason:string}[]; batches?:{label:string;keys:string[];reason:string}[]; absence_days?:{date:string;label:string}[]; selection_id: string; choices: {key:string;label:string;data:Record<string,any>}[]; schools:{id:number;name:string}[]; layouts:{id:number;name:string;version:number}[]; work_days?:{service_date:string;menu_names:string[];menu_count:number;reason:string;missing:string[]}[] };
type TaskReview = {id:string;state:string;summary:string;evidence:{operation:string;data:any}[];actions:{operation:string;parameters:any}[];decision?:{approve:boolean;message:string}};
type ChatMessage = {question_map?:QuestionMap;id:string;role:"assistant"|"user";text:string;question_id?:string;options?:string[];process_context?:{answered:number;total:number;kind?:string}};
type Run = { business?:BusinessProgress; business_messages?:ChatMessage[]; request_key?:string; provider?:string; usage?:{estimated?:boolean}; lunch_review?:Record<string,string>[]; shift_review?:ShiftReviewData; conversation?:ChatMessage[]; pending_question?:ChatMessage; task_review?:TaskReview; task_inputs?:{inputs?:Record<string,any>;targets?:{label:string;data:Record<string,any>}[];business_workflow?:{fax_review_only?:boolean}}; task_id?: string; fax_items?: Fax[]; id: string; instruction: string; domains: string[]; status: string; cap: number; spent: number;
  events?: { id: number; kind: string; payload: Record<string, any> }[];
  source_attached?:boolean;
  provisional_menu_amount?:{name:string;quantity:number;unit:string;provisional:true}|null;
  trial_area_names?:{order_id:string;names:Record<string,string>}|null;
  trial_invoice_columns?:{order_id:string;invoice_columns:{source:string;name:string}[]}|null;
  generation?:number;
  native_upgrade?:{previous_sha256:string;current_sha256:string;previous_sources:Record<string,{source_revision:string}>;current_sources:Record<string,{source_revision:string}>}|null;
  event_page?:AssistantEventPage;
  fax_page?:{next_after:number|null;state:string;summary:{total:number;states:Record<string,number>}};
  artifact_page?:{next_after:number|null};
  artifacts?: { id: string; name: string; size: number }[] };
type Budget = { monthly_cents: number; spent_cents: number; reserved_cents: number; available_cents: number; notice: string;
  reservations?: { id: string; instruction: string; status: string; reserved: number }[] };
type HospitalSource = {uri:string;sha256:string;captured_at:string;orders:{order_id:string;facility_id:string;week:string}[]};
type Configuration = { history_cleanup?:boolean; direct?:boolean; preparation?:Record<string,string>; hospital_source?:HospitalSource; run_cap_cents?:number; provider_id?:string; provider?:string; providers?:{id:string;label:string;missing:string[]}[]; missing: string[]; domains: Record<string, { configured: boolean; baseline_ready: boolean; data?: string }>; budget: Budget };
const labels: Record<string, string> = { hospital: "病院注文", shift: "シフト", "school-lunch": "学校給食" };
const states: Record<string, string> = { preparing: "準備中", running: "処理中", waiting_input: "確認待ち", completed: "完了", stopping: "停止中", stopped: "停止済み", rolled_back: "元に戻しました", failed: "準備失敗", reconciliation_required: "結果の照合が必要", stop_pending: "業務停止済み・接続先の停止確認中", rollback_stop_pending: "復元済み・接続先の停止確認中", budget_reached: "予算到達" };
const dollars = (cents: number) => `$${(cents / 100).toFixed(2)}`;
const cents = (text: string) => {
  if (!/^\d+(\.\d{1,2})?$/.test(text)) throw new Error("金額は小数点以下2桁までで入力してください");
  const [whole, fraction = ""] = text.split(".");
  return Number(whole) * 100 + Number(fraction.padEnd(2, "0"));
};
const faxCorrectionKey = (runId:string,fax:Fax) => JSON.stringify([runId,fax.fax_id,fax.review?.id]);

export function AssistantScreen({adminView=false}:{adminView?:boolean}) {
  const targetRequest=useRef(0);
  const pageRef=useRef<HTMLElement>(null);
  const selectedId=useRef<string|undefined>(undefined);
  const pendingRequests=useRef(0);
  const reconcilingCreate=useRef(false);
  const progressRequest=useRef(0);
  const progressAlive=useRef(true);
  useEffect(()=>{progressAlive.current=true;return()=>{progressAlive.current=false;++progressRequest.current;};},[]);
  const progressRecord=useRef<Run|null>(null);
  const resources=useRef({id:'',fax:0,artifact:0,state:''});
  const [faxBack,setFaxBack]=useState<number[]>([]);
  const [artifactBack,setArtifactBack]=useState<number[]>([]);
  const [choosingTask,setChoosingTask]=useState(true);
  const [loadingTargets,setLoadingTargets]=useState(false);
  const [config, setConfig] = useState<Configuration | null>(null);
  const [hospitalSourceUri,setHospitalSourceUri]=useState("");
  const [hospitalSourceHash,setHospitalSourceHash]=useState("");
  const history=useAssistantHistory();
  const runs=history.items;
  const [selected, setSelected] = useState<Run | null>(null);
  const [domain, setDomain] = useState("hospital");
  const [tasks, setTasks] = useState<Task[]>([]);
  const [taskId, setTaskId] = useState("");
  const [corrections, setCorrections] = useState<Record<string, string>>({});
  const [readOnlyFaxes, setReadOnlyFaxes] = useState(() => new Set<string>());
  const [closedFaxPreviews, setClosedFaxPreviews] = useState(() => new Set<string>());
  const [dirtyFaxes, setDirtyFaxes] = useState(() => new Set<string>());
  const [targetMonth,setTargetMonth]=useState("");
  const [serviceDate,setServiceDate]=useState("");
  const [absenceDate,setAbsenceDate]=useState("");
  const [schoolId,setSchoolId]=useState("");
  const [sourceRunId,setSourceRunId]=useState("");
  const [runCapUsd,setRunCapUsd]=useState("");
  const [selection,setSelection]=useState<Selection|null>(null);
  const [targetKeys,setTargetKeys]=useState<string[]>([]);
  const [layoutId,setLayoutId]=useState("");
  const [reviewMessages,setReviewMessages]=useState<Record<string,string>>({});
  const reviewMessageKey=JSON.stringify([selected?.id,selected?.task_review?.id]);
  const reviewMessage=reviewMessages[reviewMessageKey] || "";
  const setReviewMessage=(value:string)=>setReviewMessages(previous=>({...previous,[reviewMessageKey]:value}));
  const [month, setMonth] = useState("");
  const [replyDrafts,setReplyDrafts]=useState<Record<string,string>>({});
  const replyKey=JSON.stringify([selected?.id,selected?.pending_question?.question_id]);
  const reply=replyDrafts[replyKey] || "";
  const setReply=(value:string)=>setReplyDrafts(previous=>({...previous,[replyKey]:value}));
  const [error, setError] = useState("");
  const [pollNotice, setPollNotice] = useState("");
  const [busy, setBusy] = useState(false);
  const [controlling,setControlling]=useState(false);
  const [controlNotice,setControlNotice]=useState("");
  const [trialMenuDrafts,setTrialMenuDrafts]=useState<Record<string,{name:string;quantity:string;unit:string}>>({});
  const trialMenu=trialMenuDrafts[selected?.id || ""] || {name:"",quantity:"",unit:"g"};
  const [trialAreaOrder,setTrialAreaOrder]=useState("");
  const [trialAreaNames,setTrialAreaNames]=useState("");
  const [trialAreaReason,setTrialAreaReason]=useState("");
  const [trialInvoiceOrder,setTrialInvoiceOrder]=useState("");
  const [trialInvoiceReview,setTrialInvoiceReview]=useState("");
  const [trialInvoiceReason,setTrialInvoiceReason]=useState("");
  const setTrialMenu=(patch:Partial<typeof trialMenu>)=>{
    if(selected)setTrialMenuDrafts(previous=>({...previous,[selected.id]:{...trialMenu,...patch}}));
  };
  const [pendingReply,setPendingReply]=useState<{runId:string;questionId?:string}|null>(null);
  const [pendingDecision,setPendingDecision]=useState<{runId:string;reviewId:string;faxId?:string}|null>(null);
  const [confirmRollback,setConfirmRollback]=useState(false);
  const [pendingCreate,setPendingCreate]=useState<string|null>(null);
  const [requestKey, setRequestKey] = useState("");
  const [source, setSource] = useState<File | null>(null);
  const [sourceChecked, setSourceChecked] = useState(false);

  function receiveRun(run: Run) {
    setSelected(run);
    history.patch(run);
    setPendingReply(pending=>pending?.runId===run.id && (run.status!=="waiting_input" || run.pending_question?.question_id!==pending.questionId) ? null : pending);
    setPendingDecision(pending=>{
      if(!pending || pending.runId!==run.id)return pending;
      const fax=pending.faxId ? run.fax_items?.find(fax=>fax.fax_id===pending.faxId) : undefined;
      const review=pending.faxId ? fax?.review : run.task_review;
      const state=pending.faxId ? fax?.state : run.task_review?.state;
      return ["completed","stopped","rolled_back","rollback_stop_pending","failed","reconciliation_required"].includes(run.status)
        || review && review.id!==pending.reviewId || state && state!=="awaiting_approval" ? null : pending;
    });
  }

  async function readRun(id:string) {
    if(resources.current.id!==id){resources.current={id,fax:0,artifact:0,state:''};setFaxBack([]);setArtifactBack([]);}
    const ticket=++progressRequest.current;
    const previous=progressRecord.current?.id===id?progressRecord.current:null;
    let data:Run;
    try {
      const response=await apiClient.get<Run>(`/assistant-trial/runs/${id}`,{
        params:{events_after:previous?.event_page?.next_event ?? 0,faxes_after:resources.current.fax,
          fax_state:resources.current.state,artifacts_after:resources.current.artifact},
      });
      data=response.data;
    } catch(error) {
      if(!progressAlive.current || selectedId.current!==id || ticket!==progressRequest.current)return;
      throw error;
    }
    if(!progressAlive.current || selectedId.current!==id || ticket!==progressRequest.current)return;
    const merged={...data,events:mergeAssistantHistory(previous?.events,data.events),
      conversation:mergeAssistantHistory(previous?.conversation,data.conversation),
      business_messages:mergeAssistantHistory(previous?.business_messages,data.business_messages)};
    progressRecord.current=merged;receiveRun(merged);
  }

  async function moveResources(kind:'fax'|'artifact', direction:'next'|'previous'|'reset', state?:string) {
    if(!selected)return;
    const old=resources.current, stack=kind==='fax'?faxBack:artifactBack;
    const next=kind==='fax'?selected.fax_page?.next_after:selected.artifact_page?.next_after;
    if(direction==='next'&&next==null || direction==='previous'&&!stack.length)return;
    const cursor=direction==='next'?next!:direction==='previous'?stack[stack.length-1]:0;
    const revised={...old,[kind]:cursor,...(state===undefined?{}:{state})};
    const revisedStack=direction==='next'?[...stack,old[kind]]:direction==='previous'?stack.slice(0,-1):[];
    const setBack=kind==='fax'?setFaxBack:setArtifactBack;
    resources.current=revised;setBack(revisedStack);
    try {await readRun(selected.id);}
    catch(error){if(resources.current===revised){resources.current=old;setBack(stack);}throw error;}
  }

  const [loadAttempt, retryLoad] = useState(0);
  async function load(id?: string) {
    const configuration = apiClient.get<Configuration>("/assistant-trial/config").then(response => setConfig(response.data));
    await Promise.all([
      configuration,
      history.refresh(),
      apiClient.get<Task[]>("/assistant-trial/tasks").then(async response => { await configuration; setTasks(response.data); }),
      ...(id ? [readRun(id)] : []),
    ]);
  }
  useEffect(()=>{
    if (!selected?.id) return;
    window.history.replaceState(window.history.state, "", "#run="+selected.id);
  }, [selected?.id]);
  async function reconcileCreate(key:string) {
    if(reconcilingCreate.current)return;
    reconcilingCreate.current=true;
    try {
    const response=await apiClient.get<{run:Run|null}>("/assistant-trial/run-lookup",{params:{request_key:key}});
    const run=response.data.run;
    if(!run)return;
    history.patch(run);
    if(selectedId.current!==run.id){selectedId.current=run.id;setSelected(run);}
    setPendingCreate(null);setRequestKey("");
    await refreshAfterCommand(run.id);
    } finally {reconcilingCreate.current=false;}
  }
  useEffect(()=>{
    if(!pendingCreate)return;
    let active=true,polling=false;
    const timer=setInterval(async()=>{
      if(!active || polling || document.hidden)return;
      polling=true;
      try {await reconcileCreate(pendingCreate);}
      catch {if(active)setPollNotice("受付状況を再確認しています。同じ依頼は再送していません。");}
      finally {polling=false;}
    },5000);
    return ()=>{active=false;clearInterval(timer);};
  },[pendingCreate]);
  async function refreshAfterCommand(id: string) {
    try { await load(id); setPollNotice(""); }
    catch { setPollNotice("進捗を取得できませんでした。再確認しています。作業は再送していません。"); }
  }
  useEffect(() => {
    let active=true,timer:ReturnType<typeof setTimeout>;
    const match = /^#run=([a-zA-Z0-9_-]+)$/.exec(window.location.hash);
    const resumeId = match?.[1];
    if (resumeId) selectedId.current = resumeId;
    async function initialLoad(){
      try {await load(resumeId);if(active)setPollNotice("");}
      catch(e:any){
        if(!active)return;
        if(e.response && e.response.status<500){showError(e);return;}
        setPollNotice("作業一覧を取得できませんでした。作業一覧を再確認しています。業務操作は再送していません。");
        timer=setTimeout(initialLoad,5000);
      }
    }
    void initialLoad();
    return ()=>{active=false;clearTimeout(timer);};
  }, [loadAttempt]);
  useEffect(()=>{
    if(adminView || selected || !runs.some(run => !terminalRun(run.status)))return;
    let active=true,polling=false;
    const timer=setInterval(async()=>{
      if(polling || document.hidden || history.loading)return;
      polling=true;
      try{if(active)await history.refresh();}
      catch{if(active)setPollNotice("進み具合を取得できませんでした。自動で再確認します。");}
      finally{polling=false;}
    },2500);
    return()=>{active=false;clearInterval(timer);};
  },[selected?.id,adminView,runs.some(run => !terminalRun(run.status)),history.refresh,history.loading]);
  useEffect(() => {
    setPollNotice("");
    if (!selected) return;
    let active = true;
    const id = selected.id;
    if (terminalRun(selected.status)) {
      if (adminView) void apiClient.get<Budget>("/assistant-trial/budget")
        .then(({data}) => { if (active && selectedId.current === id) setConfig(c => c ? {...c, budget: data} : c); })
        .catch(() => { if (active) setPollNotice("利用料金を取得できませんでした。"); });
      return () => { active = false; };
    }
    let polling = false;
    const timer = setInterval(async () => {
      if (polling || document.hidden || pendingRequests.current>0) return;
      polling = true;
      try {
        await readRun(id);
        if (active && selectedId.current===id) setPollNotice("");
        if (adminView) {
          try {
            const b = await apiClient.get<Budget>("/assistant-trial/budget");
            if (active && selectedId.current===id) setConfig(c => c ? { ...c, budget: b.data } : c);
          } catch { if (active) setPollNotice("利用料金を取得できませんでした。再確認しています。"); }
        }
      } catch { if (active) setPollNotice("進捗を取得できませんでした。再確認しています。作業は再送していません。"); }
      finally { polling = false; }
    }, 2500);
    return () => { active = false; clearInterval(timer); };
  }, [selected?.id, selected?.status, adminView]);

  useEffect(()=>{setSource(null);setSourceChecked(false);setConfirmRollback(false);},[selected?.id]);

  function showError(e: any) {
    const data = e?.response?.data;
    if (e?.response?.status === 409 && data?.code === "monthly_budget_unavailable" && data.budget) {
      const budget = data.budget;
      setError(`月次予算の空きが足りないため、依頼を開始していません。依頼上限 ${dollars(budget.requested_cents)}、利用可能 ${dollars(budget.available_cents)}（月次上限 ${dollars(budget.monthly_cents)}、使用済み ${dollars(budget.spent_cents)}、予約中 ${dollars(budget.reserved_cents)}）。`);
      return;
    }
    if(e.response?.status===403 && /病院注文の利用権限|試用担当者だけ/.test(data?.detail || "")){
      setError("このアカウントでは依頼を開けません。システム選択で「病院注文」が表示されるか確認し、表示されない場合は管理者に利用権限の確認を依頼してください。");return;
    }
    const detail = data?.detail;
    if(detail?.error==="sheet_quantity_review_required" || detail==="sheet_quantity_review_required"){
      setError("未確定の数量があります。FAXの確認案で原本と照合し、数字を訂正するか、注文がないセルだけ「空欄を確認」を選び、「確認案に訂正を反映」を押してください。");return;
    }
    if(e.response?.status===403 && typeof detail==="string" && detail.includes("認証リクエスト")){
      setError("ログイン状態を確認できません。再ログイン後に作業一覧から元の依頼を開き、処理状況を確認してください。");return;
    }
    const text = typeof detail === "string" ? detail : Array.isArray(detail) ? detail.map(item=>item.msg || item.message).filter(Boolean).join("。") : detail?.message || e?.message || "処理を進められませんでした。入力内容を確認してください。";
    setError(!adminView && /(?:API|revision|draft_id|If-Match|接続先|token|timeout)/i.test(text)
      ? "処理結果を確認できませんでした。同じ操作を繰り返さず、作業一覧で依頼の状態を確認してください。" : text);
  }
  async function act(fn: () => Promise<void>) {
    pendingRequests.current++;setError(""); setBusy(true);
    try { await fn(); } catch (e) { showError(e); } finally { pendingRequests.current--;setBusy(pendingRequests.current>0); }
  }
  async function submitDecision(url:string,data:{review_id:string;approve:boolean;message:string},faxId?:string) {
    if(!selected)return;
    setPendingDecision({runId:selected.id,reviewId:data.review_id,faxId});
    try {await assistantApi.post(url,data);setPendingDecision(null);return true;}
    catch(e:any) {
      if(!e.response || e.response.status>=500)return false;
      setPendingDecision(null);throw e;
    }
  }
  async function submitReply(data:{message:string;question_id?:string;option?:string}) {
    if(!selected)return;
    const id=selected.id;
    setPendingReply({runId:id,questionId:data.question_id});
    try {await assistantApi.post(`/assistant-trial/runs/${id}/reply`,data);setPendingReply(null);return true;}
    catch(e:any) {
      if(!e.response || e.response.status>=500)return false;
      setPendingReply(null);throw e;
    }
  }
  async function send(e: FormEvent) {
    e.preventDefault();
    const startApproval = config?.direct && selection && preparation ? {
      task:taskId, selection:selection.selection_id, changes:preparation,
      targets:taskId==="hospital_pending_faxes" ? [] : targetKeys, layout:layoutId ? Number(layoutId) : null
    } : undefined;
    if (config?.direct && (!startApproval || !window.confirm([
      task?.label, startTargets, "確定承認前の処理", preparation,
      "通常業務のデータを使用します。停止しても保存済みの変更は戻りません。対象と処理内容を承認して開始しますか？"
    ].filter(Boolean).join("\n")))) return;
    await act(async () => {
      const key = requestKey || crypto.randomUUID(); setRequestKey(key);
      setPendingCreate(key);
      try {
        const response = await assistantApi.post<Run>("/assistant-trial/runs", { request_key: key, task_id: taskId, ...(config?.direct ? {direct_approval:startApproval,pending_selection:taskId==="hospital_pending_faxes" ? selection?.selection_id : undefined} : {}), ...(runCapUsd ? {cap_cents:cents(runCapUsd)} : {}), ...(taskId === "hospital_pending_faxes" ? {hospital_source_sha256:selection?.hospital_source?.sha256} : {selection_id:selection?.selection_id,target_keys:targetKeys,layout_id:layoutId ? Number(layoutId):null}) });
        if(selectedId.current!==response.data.id){selectedId.current=response.data.id;setSelected(response.data);}
        setPendingCreate(null);setRequestKey("");await refreshAfterCommand(response.data.id);
      } catch(e:any) {
        if(!e.response || e.response.status>=500){
          try {await reconcileCreate(key);}catch {setPollNotice("受付状況を再確認しています。同じ依頼は再送していません。");}
          return;
        }
        setPendingCreate(null);throw e;
      }
    });
  }
  async function control(action: string) {
    if (!selected || controlling) return;
    setConfirmRollback(false);
    const id = selected.id;
    setControlling(true);
    setControlNotice(action==="stop" ? "接続先へ停止状況を確認しています…" : action==="rollback" ? "開始前の状態へ戻しています…" : "処理結果を確認しています…");
    try {await act(async () => {
      try {
        const upgrade=action==="upgrade-native" && selected.native_upgrade ? {generation:selected.generation,
          previous_sha256:selected.native_upgrade.previous_sha256,current_sha256:selected.native_upgrade.current_sha256}:undefined;
        const response=await assistantApi.post<Run | {run:Run}>(`/assistant-trial/runs/${id}/${action}`,upgrade);
        if(selectedId.current!==id)return;
        const run="run" in response.data ? response.data.run : response.data;
        receiveRun(run);
        setControlNotice(["stop_pending","rollback_stop_pending"].includes(run.status)
          ? "停止を再確認しました。業務の書込みは停止済みですが、接続先の停止完了はまだ確認できていません。履歴を残して作業一覧に戻れます。"
          : run.status==="stopped" ? "停止の確認が完了しました。"
          : run.status==="rolled_back" ? "開始前の状態への復元と停止の確認が完了しました。"
          : "処理結果を取得しました。現在の状態を確認してください。");
      } catch(e:any) {
        if(selectedId.current!==id)return;
        setControlNotice(!e.response || e.response.status>=500
          ? "操作結果を受信できませんでした。停止完了とは判断せず、現在の状態を再確認しています。"
          : "操作を完了できませんでした。下のエラー内容を確認してください。");
        if(e.response && e.response.status<500)throw e;
      }
      await refreshAfterCommand(id);
    });}
    finally {setControlling(false);}
  }

  async function registerMissingMenu(event:FormEvent<HTMLFormElement>,name:string) {
    event.preventDefault();
    if(!selected || !config || !selected.business?.block_id || busy || controlling || pendingRequests.current)return;
    const id=selected.id, block_id=selected.business.block_id;
    const form=new FormData(event.currentTarget);
    const data={block_id,name,quantity:Number(form.get("quantity")),unit:form.get("unit"),
      reason:String(form.get("reason") || "").trim(),provisional:!config.direct};
    if(!data.reason){setError("数量と単位を確認した資料や担当者を入力してください。");return;}
    await act(async()=>{
      try{
        await assistantApi.post(`/assistant-trial/runs/${id}/fax-menu-amount`,data);
      }catch(e:any){
        if(!e.response || e.response.status>=500){
          setControlNotice("登録結果を確認中です。再送せず、この依頼の状態を確認してください。");
          await refreshAfterCommand(id);
          return;
        }
        throw e;
      }
      if(selectedId.current===id){
        setControlNotice("登録した一人量と単位を読み戻して確認しました。未確定の数量がある場合は、原本を確認して訂正を反映してください。");
        await refreshAfterCommand(id);
      }
    });
  }
  async function registerTrialMenuAmount(event: FormEvent) {
    event.preventDefault();
    if(!selected || busy || controlling)return;
    const id=selected.id;
    await act(async()=>{
      await assistantApi.post(`/assistant-trial/runs/${id}/trial-menu-amount`,{
        name:trialMenu.name,quantity:Number(trialMenu.quantity),unit:trialMenu.unit,
        provisional:true,reason:"検証用仮設定。実運用の一人量は未確認。",
      });
      if(selectedId.current===id){setTrialMenuDrafts(previous=>{const copy={...previous};delete copy[id];return copy;});await refreshAfterCommand(id);}
    });
  }
  async function registerTrialAreaNames(event: FormEvent) {
    event.preventDefault();
    if(!selected || busy || controlling)return;
    const id=selected.id;
    await act(async()=>{
      const names=JSON.parse(trialAreaNames);
      await assistantApi.post(`/assistant-trial/runs/${id}/trial-area-names`,{
        order_id:trialAreaOrder,names,reason:trialAreaReason,
      });
      if(selectedId.current===id){setTrialAreaOrder("");setTrialAreaNames("");setTrialAreaReason("");await refreshAfterCommand(id);}
    });
  }
  async function registerTrialInvoiceColumns(event: FormEvent) {
    event.preventDefault();
    if(!selected || busy || controlling)return;
    const id=selected.id;
    await act(async()=>{
      const review=JSON.parse(trialInvoiceReview);
      const upgrade=selected.native_upgrade;
      await assistantApi.post(`/assistant-trial/runs/${id}/trial-invoice-columns`,{
        ...review,order_id:trialInvoiceOrder,reason:trialInvoiceReason,
        ...(upgrade ? {native_upgrade:{generation:selected.generation,previous_sha256:upgrade.previous_sha256,current_sha256:upgrade.current_sha256}} : {}),
      });
      if(selectedId.current===id){setTrialInvoiceOrder("");setTrialInvoiceReview("");setTrialInvoiceReason("");await refreshAfterCommand(id);}
    });
  }
  const task = tasks.find(t => t.id === taskId && t.domain === domain);
  const targetsReady=taskId==="hospital_pending_faxes" ? !!selection : !!selection && (!task?.month || !!selection.inputs?.month) && !!targetKeys.length && (task?.target_kind!=="menu" || !!task?.date || !!layoutId);
  const preparation = config?.preparation?.[taskId];
  const startTargets = [
    selection?.schools.find(x=>String(x.id)===schoolId)?.name,
    selection?.inputs?.service_date || selection?.inputs?.month, selection?.inputs?.absence_date,
    selection?.choices.filter(x=>taskId==="hospital_pending_faxes" || targetKeys.includes(x.key)).map(x=>x.label).join("、"),
    selection?.layouts.find(x=>String(x.id)===layoutId)?.name
  ].filter(Boolean).join(" ／ ");
  const ready = config && (!config.direct || preparation) && task && targetsReady && (!config.missing.length || task.requires_agent===false) && config.domains[domain]?.baseline_ready;
  function resetTargets() {targetRequest.current++;setLoadingTargets(false);setSelection(null);setTargetKeys([]);setLayoutId("");setRequestKey("");}
  async function fetchTargets(facility=schoolId,requestedDay?:string) {
    resetTargets();setError("");const request=targetRequest.current;
    setLoadingTargets(true);
    const key=crypto.randomUUID();
    const body={request_key:key,inputs:{...(sourceRunId ? {source_run_id:sourceRunId}:{}),...(task?.month && targetMonth ? {month:targetMonth}:{}),...(requestedDay ? {service_date:requestedDay}:{}),...(facility && task?.domain==="school-lunch" ? {facility_id:Number(facility)}:{}),...(taskId==="shift_absence" && absenceDate ? {absence_date:absenceDate}:{})}};
    let accepted=false;
    try {
      while(request===targetRequest.current){
        try {
          const response=accepted ? await apiClient.get(`/assistant-trial/target-lookups/${key}`) : await assistantApi.post(`/assistant-trial/tasks/${taskId}/target-lookups`,body);
          if(request!==targetRequest.current)return;
          accepted=true;
          if(response.data.state==='failed')throw {response:{status:409,data:{detail:response.data.result.message}}};
          if(response.data.state==='completed'){
            const result=response.data.result as Selection;
            setSelection(result);setTargetKeys(requestedDay || task?.target_kind==="month" ? result.choices.map(item=>item.key) : task?.target_kind==="school" && facility ? [facility] : []);setLayoutId("");setRequestKey("");return;
          }
        } catch(e:any){
          if(e.response && e.response.status<500)throw e;
          // Discovery is read-only and keyed. Reconnect to the same lookup.
        }
        await new Promise(resolve=>setTimeout(resolve,1500));
      }
    } catch(e) {if(request===targetRequest.current)showError(e);} finally {if(request===targetRequest.current)setLoadingTargets(false);}
  }
  function chooseWorkDay(day:string){
    setServiceDate(day);const matches=selection!.choices.filter(item=>item.data.service_date===day);setRequestKey("");
    if(matches.length)setTargetKeys(matches.map(item=>item.key));else void fetchTargets(schoolId,day);
  }
  useEffect(()=>()=>{targetRequest.current++;},[]);
  async function taskDecision(approve:boolean) {
    if (!selected?.task_review) return;
    await act(async()=>{const accepted=await submitDecision(`/assistant-trial/runs/${selected.id}/decision`,{review_id:selected.task_review!.id,approve,message:approve ? "" : reviewMessage});if(accepted)setReviewMessage("");await refreshAfterCommand(selected.id);});
  }
  async function download(file: { id: string; name: string }) {
    if (!selected) return;
    const response = await apiClient.get(`/assistant-trial/runs/${selected.id}/artifacts/${file.id}`, { responseType: "blob",timeout:BUSINESS_TIMEOUT });
    const url = URL.createObjectURL(response.data); const link = document.createElement("a"); link.href = url; link.download = file.name; link.click(); setTimeout(() => URL.revokeObjectURL(url), 60000);
  }
  async function decide(fax: Fax, approve: boolean) {
    if (!selected || !fax.review) return;
    await act(async () => { await submitDecision(`/assistant-trial/runs/${selected.id}/faxes/${fax.fax_id}/decision`, { review_id: fax.review!.id, approve, message: approve ? "" : corrections[faxCorrectionKey(selected.id,fax)] || "" },fax.fax_id); await refreshAfterCommand(selected.id); });
  }
  async function editFax(event:FormEvent<HTMLFormElement>, fax:Fax) {
    event.preventDefault();
    if (!selected || !fax.review) return;
    const form = new FormData(event.currentTarget);
    const {fields = [], rows = []} = fax.review.sheet;
    const edits = rows.flatMap((row, i) => fields.flatMap((field, j) => {
      const value = form.get(`cell-${i}-${j}`);
      const confirm = value === "" && form.has(`blank-${i}-${j}`);
      if (typeof value !== "string" || (!confirm && value === String(row[j] ?? ""))) return [];
      return [{date_mmdd: row[fields.indexOf("date_mmdd")], daypart: row[fields.indexOf("daypart")],
        menu: row[fields.indexOf("menu")], field, value, ...(confirm ? {confirm_blank:"true"} : {})}];
    }));
    if (!edits.length) return;
    const id = selected.id;
    const reviewId = fax.review.id;
    const key = faxCorrectionKey(id,fax);
    await act(async () => {
      try {
        await assistantApi.post(`/assistant-trial/runs/${id}/faxes/${fax.fax_id}/decision`,
          {review_id:reviewId, approve:false, cell_edits:edits});
      } catch (e:any) {
        if (e.response && e.response.status < 500) throw e;
        await refreshAfterCommand(id);
        throw new Error("訂正の受付結果を受信できませんでした。再送せず、現在の確認案を表示します。");
      }
      await refreshAfterCommand(id);
      setDirtyFaxes(keys=>toggleFaxFlag(keys,key,false));
    });
  }
  async function restoreFaxSource(fax:Fax) {
    if (!selected || !fax.review) return;
    const id = selected.id;
    await act(async () => {
      await assistantApi.post(`/assistant-trial/runs/${id}/faxes/${fax.fax_id}/decision`,
        {review_id:fax.review!.id, approve:false, restore_source:true});
      await refreshAfterCommand(id);
    });
  }
  const view=selected ? businessProgress(selected) : null;
  const terminal=!!selected && (adminView ? ["completed","stopped","rolled_back","failed"].includes(selected.status) : ["completed","archived"].includes(view!.state));
  const awaitingSource=selected?.status==="waiting_input" && (adminView || view?.next_action==="source") && selected.task_id==="lunch_import" && !(selected.source_attached ?? selected.events?.some(event=>event.kind==="source"));
  const budgetPaused=view?.state==="budget_paused";
  const faxReviewOnly=selected?.task_inputs?.business_workflow?.fax_review_only===true;
  const awaitingReview=(selected?.status==="running" && !budgetPaused || budgetPaused && view?.next_action==="approve" && selected?.task_id!=="hospital_review_faxes") && (adminView || view?.next_action==="approve") && selected?.task_review?.state==="awaiting_approval";
  const faxReviews=selected?.fax_items?.filter(fax=>fax.state==="awaiting_approval") || [];
  const hasFaxReview=(selected?.fax_page?.summary.states.awaiting_approval ?? faxReviews.length)>0;
  const canReopenFaxes=selected?.status==="reconciliation_required" && selected.task_id==="hospital_pending_faxes"
    && (hasFaxReview || faxReviewOnly || selected.fax_items?.some(fax=>fax.state==="needs_correction"));
  const question=selected?.status==="waiting_input" ? selected.pending_question : undefined;
  const decisionPending=!!selected && pendingDecision?.runId===selected.id;
  const replyPending=!!selected && pendingReply?.runId===selected.id;
  const needsAnswer=selected?.status==="waiting_input" && !!selected.pending_question && !awaitingSource && (adminView || view?.next_action==="answer");
  const stage=selected ? selected.status==="completed" ? 3 : selected.task_review || selected.fax_items?.some(fax=>!!fax.review) || needsAnswer || awaitingSource ? 2 : 1 : choosingTask ? 0 : 1;
  const attention=!!selected && ["failed","reconciliation_required","budget_reached","stop_pending","rollback_stop_pending"].includes(selected.status);
  const attentionReason=attention ? [...(selected?.conversation || [])].reverse().find(message=>message.role==="assistant")?.text : "";
  const latestAgentText=[...(selected?.conversation || [])].reverse().find(message=>message.role==="assistant")?.text;
  const technicalTitle=selected ? selected.status==="completed" ? "作業が完了しました" : selected.status==="rolled_back" ? "開始前の状態に戻しました" : selected.status==="stopped" ? "作業を停止しました" : selected.status==="stopping" ? "作業の停止を確認しています" : awaitingSource ? "原本ファイルを添付してください" : awaitingReview || hasFaxReview ? "内容を確認してください" : needsAnswer ? "この質問にお答えください" : attention ? "処理状況の確認が必要です" : selected.task_review?.state==="approved" ? "承認した内容で作業を進めています" : selected.task_review?.state==="needs_correction" ? "訂正内容を反映しています" : "エージェントが作業を進めています" : choosingTask ? "どの作業を行いますか？" : "こちらの作業はいかがですか？";
  const issues=view?.issues || [];
  const [menuEditor,setMenuEditor]=useState<{id:string;path:string}|null>(null);
  const menuIssue=issues.some(i=>i.kind==="menu" || i.kind==="garnish");
  const nextTitle=(!adminView || issues.length>0) && view ? view.title : technicalTitle;
  const messages=adminView ? selected?.conversation : selected?.business_messages;
  function selectTask(id:string) {const value=tasks.find(t=>t.id===id)!;setDomain(value.domain);setTaskId(id);setTargetMonth("");setServiceDate("");setSchoolId("");setSourceRunId("");setAbsenceDate("");resetTargets();setChoosingTask(false);setError("");}
  type RemovalTarget = Pick<AssistantRunSummary, "id" | "status" | "instruction">;
  const [removal, setRemoval] = useState<RemovalTarget[]>([]);
  const [historyNotice, setHistoryNotice] = useState("");
  const removalDialog = useRef<HTMLDialogElement>(null);
  function removeHistory(targets: RemovalTarget[]) {
    if (!config?.history_cleanup || busy || !targets.length) return;
    setRemoval(targets);
    setHistoryNotice("");
    removalDialog.current?.showModal();
  }
  async function confirmRemoval() {
    if (busy || !removal.length || !config?.history_cleanup) return;
    const ids = removal.filter(run => terminalRun(run.status)).map(run => run.id);
    const active = removal.filter(run => !terminalRun(run.status));
    const pending: string[] = [];
    setHistoryNotice("履歴から削除しています…");
    for (const run of active) {
      setHistoryNotice(`「${run.instruction}」の停止を確認しています…`);
      try {
        const {data} = await assistantApi.post<Run>(`/assistant-trial/runs/${run.id}/stop`, {});
        if (data.id === run.id && terminalRun(data.status)) {
          ids.push(run.id);
          continue;
        }
      } catch {
        // Keep the entry when the stop could not be verified.
      }
      pending.push(run.instruction);
    }
    try {
      if (ids.length) {
        setHistoryNotice(`${ids.length}件を履歴から削除しています…`);
        const {data} = await assistantApi.post<{removed:string[]}>("/assistant-trial/run-history/remove", { ids });
        if (data.removed.length !== ids.length || !ids.every(id => data.removed.includes(id))) {
          throw new Error("削除結果が依頼と一致しません");
        }
        history.remove(data.removed);
        if (selectedId.current && ids.includes(selectedId.current)) newTask();
      }
      setHistoryNotice(`作業履歴から${ids.length}件削除しました。` + (pending.length
        ? `停止を確認できない${pending.length}件（${pending.join("、")}）は残しています。時間をおいて再度削除してください。` : ""));
    } catch {
      setHistoryNotice("削除の完了を確認できませんでした。最新の履歴を確認し、残っている依頼を再度削除してください。");
    }
    try { await history.refresh(true); }
    catch { setHistoryNotice(value => value + " 一覧を再取得できませんでした。ページを再読み込みしてください。"); }
  }
  function removeButton(run: Pick<AssistantRunSummary, "id" | "status" | "instruction">) {
    return config?.history_cleanup && <button className="history-delete" disabled={busy}
      aria-label={`${run.instruction}を履歴から削除`} title="履歴から削除" onClick={() => removeHistory([run])}>削除</button>;
  }
  function newTask(){window.history.replaceState(window.history.state,"",window.location.pathname+window.location.search);selectedId.current=undefined;setSelected(null);setChoosingTask(true);resetTargets();setError("");setControlNotice("");}
  async function openRun(id:string){selectedId.current=id;setControlNotice("");await act(()=>load(id));}
  useEffect(()=>{
    if(adminView || selected || choosingTask || !task || !config?.domains[domain]?.baseline_ready)return;
    const timer=setTimeout(()=>{void fetchTargets();},250);
    return ()=>clearTimeout(timer);
  },[task?.id,domain,targetMonth,absenceDate,schoolId,sourceRunId,choosingTask,selected?.id,config?.domains[domain]?.baseline_ready,adminView]);
  const focusStep=error ? "error:"+error : selected ? [selected.id,selected.status,selected.pending_question?.question_id,selected.task_review?.id,selected.task_review?.state].join(":") : choosingTask ? "choose" : "target:"+taskId;
  useEffect(()=>{if(adminView)return;const element=pageRef.current?.querySelector<HTMLElement>(error ? ".assistant-error" : selected ? needsAnswer ? ".answer-panel h3" : ".next-action h3" : ".request-panel h2");if(element){element.tabIndex=-1;element.focus({preventScroll:true});element.scrollIntoView?.({block:"start"});}},[focusStep,adminView]);
  function resourcePages(kind:'fax'|'artifact') {
    if(!selected)return null;
    const page=kind==='fax'?selected.fax_page:selected.artifact_page;
    if(!page)return null;
    const back=kind==='fax'?faxBack:artifactBack;
    return <nav aria-label={kind==='fax'?'FAXのページ':'ファイルのページ'} style={{display:'flex',flexWrap:'wrap',alignItems:'center',gap:8}}>
      {kind==='fax'&&selected.fax_page&&<>
        <span>全{selected.fax_page.summary.total}件・確認待ち{selected.fax_page.summary.states.awaiting_approval??0}件</span>
        <label>表示するFAX<select value={selected.fax_page.state} disabled={busy||decisionPending}
          onChange={event=>void act(()=>moveResources('fax','reset',event.target.value))}>
          <option value="">すべて</option><option value="awaiting_approval">確認待ち</option>
        </select></label>
      </>}
      <button title="前のページ" aria-label="前のページ" disabled={busy||decisionPending||!back.length}
        onClick={()=>void act(()=>moveResources(kind,'previous'))}>&larr;</button>
      <button title="次のページ" aria-label="次のページ" disabled={busy||decisionPending||page.next_after===null}
        onClick={()=>void act(()=>moveResources(kind,'next'))}>&rarr;</button>
      <button disabled={busy||decisionPending} onClick={()=>void act(()=>moveResources(kind,'reset'))}>最初のページ</button>
    </nav>;
  }
  function renderArtifacts(){
    const run=selected;
    if(!run || !run.artifacts?.length && !artifactBack.length)return null;
    return <section className="artifact-panel">
      <h3>{run.status==="completed" ? "完成したファイル" : "この依頼のファイル"}</h3>
      {resourcePages('artifact')}
      {run.artifacts.map(file=><div className="artifact-row" key={file.id}>
        <span><strong>{file.name}</strong><small>{["rolled_back","rollback_stop_pending"].includes(run.status)
          ? "元に戻したため取得できません" : `${Math.max(1,Math.ceil(file.size/1024))} KB`}</small></span>
        <button disabled={busy || ["rolled_back","rollback_stop_pending"].includes(run.status)} onClick={()=>act(()=>download(file))}>ダウンロード</button>
      </div>)}
    </section>;
  }
  return <main className="assistant-page" ref={pageRef}>
    {config?.history_cleanup && <dialog ref={removalDialog} className="history-confirm"
      aria-labelledby="history-confirm-title" onCancel={event => { if (busy) event.preventDefault(); }}>
      <h2 id="history-confirm-title">作業履歴から削除</h2>
      {historyNotice ? <p role="status">{historyNotice}</p> : <>
        <p>{removal.length === 1 ? `「${removal[0].instruction}」` : `このページの依頼${removal.length}件`}を履歴から削除しますか？</p>
        {removal.some(run => !terminalRun(run.status)) && <p>未完了の依頼は停止します。停止を確認できない依頼は履歴に残します。</p>}
        <p>業務データ、利用料金、監査記録は残ります。</p>
      </>}
      <div className="answer-options">
        <button disabled={busy} onClick={() => removalDialog.current?.close()}>{historyNotice ? "閉じる" : "キャンセル"}</button>
        {!historyNotice && <button className="primary" disabled={busy} onClick={() => void act(confirmRemoval)}>履歴から削除する</button>}
      </div>
    </dialog>}
    <header className="assistant-heading"><div><p className="eyebrow">業務アシスタント</p><h1>{adminView ? "利用料金の管理" : "AIに依頼"} <span className="trial-tag">{config?.direct ? "通常業務" : "試用版"}</span></h1><p className="assistant-description">{config?.direct ? "通常業務のデータに反映されます。停止しても保存済みの変更は戻りません。" : adminView ? "利用金額と上限を確認できます。" : "作業を選んだら、あとは質問に答えるだけ。内容を確認してから保存します。"}</p></div>{adminView && <Link className="quiet-link" href="/admin">管理画面へ戻る</Link>}</header>
    {error && <div role="alert" className="assistant-error">{error}</div>}
    {adminView && config && <section className="assistant-panel"><h2>今月の利用料金</h2><dl className="costs"><div><dt>使用額（概算・定価換算）</dt><dd>{dollars(config.budget.spent_cents)}</dd></div><div><dt>実行中の予約額</dt><dd>{dollars(config.budget.reserved_cents)}</dd></div><div><dt>月次上限</dt><dd>{dollars(config.budget.monthly_cents)}</dd></div><div><dt>利用可能額</dt><dd>{dollars(config.budget.available_cents)}</dd></div></dl><p className="muted">{config.budget.notice} 米ドル表示です。既存OCR等の料金は含みません。</p><form onSubmit={e=>{e.preventDefault();act(async()=>{await apiClient.put("/assistant-trial/budget",{monthly_cents:cents(month)});await load(selected?.id);});}}><label>月次予算（USD）<input value={month} onChange={e=>setMonth(e.target.value)} inputMode="decimal" placeholder={(config.budget.monthly_cents/100).toFixed(2)} required/></label><button className="primary" disabled={busy}>上限を保存する</button></form></section>}
    {adminView && !!config?.budget.reservations?.length && <section className="assistant-panel">
      <h2>予約中の依頼</h2>
      <ul>{config.budget.reservations.map(run => <li key={run.id}>
        <button className="history-row" disabled={busy} onClick={() => openRun(run.id)}>
          <span>{run.instruction} <small>{run.id.slice(0, 8)}</small></span>
          <span>{states[run.status] || run.status} · {dollars(run.reserved)}</span>
        </button>
      </li>)}</ul>
    </section>}
    {adminView && config && !config.direct && <section className="assistant-panel"><h2>病院注文の試用原本</h2>{config.hospital_source && <><p>{config.hospital_source.captured_at}</p><ul>{config.hospital_source.orders.map(order=><li key={order.order_id}>{order.order_id} / {order.facility_id} / {order.week}</li>)}</ul></>}<form onSubmit={event=>{event.preventDefault();void act(async()=>{await apiClient.put("/assistant-trial/hospital-source",{uri:hospitalSourceUri,sha256:hospitalSourceHash},{timeout:BUSINESS_TIMEOUT});resetTargets();await load(selected?.id);});}}><label>原本セットURI<input value={hospitalSourceUri} onChange={event=>setHospitalSourceUri(event.target.value)} required/></label><label>SHA-256<input value={hospitalSourceHash} onChange={event=>setHospitalSourceHash(event.target.value)} pattern="[0-9a-f]{64}" required/></label><button disabled={busy}>原本セットを登録する</button></form></section>}
    {pollNotice && <p role="status" className="muted">{pollNotice}</p>}
    {pendingCreate && <p className="assistant-notice">依頼の受付を確認しています。同じ依頼は再送していません。</p>}
    {replyPending && <p className="assistant-notice">回答の反映を確認しています。同じ回答は再送していません。</p>}
      {decisionPending && <p role="status" className="assistant-notice">承認・訂正の反映を確認しています。同じ操作は再送していません。</p>}
    {adminView && config?.providers && <section className="assistant-panel"><h2>エージェントの接続先</h2><p>変更は新しい依頼から適用します。実行中・確認待ちの依頼は元の接続先で続けます。</p><div className="answer-options">{config.providers.map(provider=><button key={provider.id} disabled={busy} aria-pressed={config.provider_id===provider.id} onClick={()=>act(async()=>{await apiClient.put("/assistant-trial/provider",{provider:provider.id});await load(selected?.id);})}>{provider.label}{config.provider_id===provider.id?"（使用中）":""}</button>)}</div>{config.providers.map(provider=><p key={provider.id}>{provider.label}：{provider.missing.length?"未設定："+provider.missing.join("、"):"設定済み"}</p>)}<p className="muted">Geminiの料金は報告トークン数と管理者が設定した単価による概算です。思考トークンを含み、割引・無料枠は適用しません。Claudeは接続先の定価換算値です。請求確定額とは異なります。</p></section>}
    {!adminView && config && (config.missing.length>0 && (!task || task.requires_agent!==false) || (selected ? selected.domains.some(key=>!config.domains[key]?.baseline_ready) : choosingTask ? !Object.values(config.domains).some(value=>value.baseline_ready) : !config.domains[domain]?.baseline_ready)) && <div className="assistant-notice"><strong>{config.direct ? "接続設定が必要です" : "試用の準備中です"}</strong><p>管理者が接続先と対象データを設定すると、選んだ作業を開始できます。</p><details><summary>設定状況</summary><p>{config.missing.length ? "接続先が未設定です。" : "接続先は設定済みです。"}</p>{Object.entries(config.domains).map(([key,value])=><p key={key}>{labels[key]}：{value.baseline_ready ? value.data==="empty_schema_no_real_order_test" ? "業務データの準備が必要" : "準備済み" : "未設定"}</p>)}</details></div>}
    {!adminView && <ol className="assistant-steps" aria-label="作業の進み具合">{["作業を選ぶ","対象を選ぶ・処理","質問・内容の確認","完了"].map((label,i)=><li key={label} aria-current={stage===i ? "step" : undefined} className={i<stage ? "done" : ""}><span>{i<stage ? "✓" : i+1}</span>{label}</li>)}</ol>}
    {!adminView && !selected && runs.some(run=>["source","question","review","working","checking"].includes(businessProgress(run).state) && !!run.business) && <section className="assistant-panel"><h2>続きがある作業</h2><p className="muted">作業を開くと、現在の進み具合や次に回答する質問を確認できます。</p>{runs.filter(run=>["source","question","review","working","checking"].includes(businessProgress(run).state) && !!run.business).map(run=><div className="history-entry" key={run.id}><button className="history-row" onClick={()=>openRun(run.id)}><strong>{run.instruction}</strong><span className="status-tag">{businessLabels[businessProgress(run).state]} →</span></button>{removeButton(run)}</div>)}</section>}
    {!adminView && !selected && <section className="assistant-panel request-panel"><div className="panel-heading"><div><p className="eyebrow">{choosingTask ? "作業の選択" : labels[domain]}</p><h2>{nextTitle}</h2></div>{!choosingTask && <button className="quiet" onClick={newTask}>作業を選び直す</button>}</div>
      {choosingTask ? <><div className="task-domain-grid">{Object.entries(labels).filter(([id])=>tasks.some(t=>t.domain===id)).map(([id,label])=><section className="task-domain-group" key={id} aria-label={label}><h3>{label}</h3><div className="assistant-task-list">{tasks.filter(t=>t.domain===id).sort((a,b)=>Number(!!b.date)-Number(!!a.date)).map((t,i,list)=><Fragment key={t.id}>{id==="school-lunch" && (i===0 || !!list[i-1].date!==!!t.date) && <h4 className="task-group-label">{t.date ? "日ごとの作業" : "月ごとの作業"}</h4>}<button className="assistant-task" onClick={()=>selectTask(t.id)}><span><strong>{t.label}</strong><small>{t.description}</small></span><span aria-hidden="true">→</span></button></Fragment>)}</div></section>)}</div>{!tasks.length && (error || pollNotice ? <button onClick={()=>{setError("");retryLoad(n=>n+1);}}>作業一覧を再読み込み</button> : <p role="status">作業項目を読み込んでいます…</p>)}</> : <form onSubmit={send}>
        <div className="context-strip"><strong>{task?.label}</strong><p>{task?.description}</p></div>
        <div className="assistant-fields">
          {!config?.direct && ["hospital_review_faxes","hospital_outputs"].includes(taskId) && <label>元にする依頼<select value={sourceRunId} onChange={e=>{setSourceRunId(e.target.value);resetTargets();}}><option value="">初期データ</option>{runs.filter(run=>["hospital_pending_faxes","hospital_review_faxes"].includes(run.task_id || "") && (taskId==="hospital_outputs" ? run.status==="completed" : ["running","waiting_input"].includes(run.status))).map(run=><option key={run.id} value={run.id}>{run.instruction}（{run.id.slice(0,8)}）</option>)}</select></label>}
          <label>この依頼の上限（USD）<input type="number" min="0.01" step="0.01" value={runCapUsd} placeholder={((config?.run_cap_cents ?? 100)/100).toFixed(2)} onChange={e=>{setRunCapUsd(e.target.value);setRequestKey("");}}/></label>
          {config && <p>月次の利用可能額：{dollars(config.budget.available_cents)}。未入力時の依頼上限：{dollars(config.run_cap_cents ?? 100)}。</p>}
          {taskId==="shift_absence" && <section className="work-day-proposals"><h3>いつの欠勤ですか？</h3><div className="answer-options">{selection?.absence_days?.map(day=><button type="button" key={day.date} aria-pressed={(absenceDate || selection.inputs?.absence_date)===day.date} onClick={()=>{setAbsenceDate(day.date);resetTargets();}}>{day.label}</button>)}</div><label>{config?.direct ? "作業日を指定する" : "別の日を指定する"}<input type="date" value={absenceDate || selection?.inputs?.absence_date || ""} onChange={e=>{setAbsenceDate(e.target.value);resetTargets();}}/></label><p className="muted">勤務期間は欠勤日から自動で確認します。</p></section>}
          {task?.domain==="school-lunch" && !!selection?.schools.length && <fieldset className="target-choices school-choices"><legend>どの学校の作業ですか？</legend>{selection.schools.map(x=><label className="target-choice" key={x.id}><input type="radio" name="school" value={x.id} checked={schoolId===String(x.id)} onChange={()=>{setSchoolId(String(x.id));setServiceDate("");setTargetMonth("");resetTargets();}}/><span>{x.name}</span></label>)}</fieldset>}
        </div>
        {task?.month && taskId!=="shift_absence" && (task.domain!=="school-lunch" || schoolId) && <section className="work-day-proposals"><h3>{taskId==="shift_next_month" ? "翌月の勤務案を作成しますか？" : "この月の作業はいかがですか？"}</h3><div className="answer-options">{selection?.month_choices?.map((period,index)=><button type="button" key={period.month} aria-pressed={(targetMonth || selection.inputs?.month)===period.month} onClick={()=>{setTargetMonth(period.month);resetTargets();}}><strong>{index===0 ? "おすすめ：" : ""}{period.label}</strong><small>{period.reason}</small></button>)}</div>{selection && !config?.direct && !selection.month_choices?.length && <p>登録済みの対象月がありません。別の月を指定して確認することもできます。</p>}<label>{config?.direct && task.domain==="school-lunch" ? "対象月を指定する" : "別の月を指定する"}<input type="month" value={targetMonth || selection?.inputs?.month || ""} onChange={e=>{setTargetMonth(e.target.value);resetTargets();}}/></label></section>}
        {!!selection?.batches?.length && <section className="work-day-proposals"><h3>こちらの対象で進めますか？</h3><div className="answer-options">{selection.batches.map((batch,index)=><button type="button" key={index} aria-pressed={batch.keys.length===targetKeys.length && batch.keys.every(key=>targetKeys.includes(key))} onClick={()=>{setTargetKeys(batch.keys);setRequestKey("");}}><strong>{batch.label}</strong><small>{batch.reason}</small></button>)}</div><p className="muted">下の一覧から個別に選ぶこともできます。</p></section>}
        {loadingTargets && <p role="status" className="muted">登録済みの対象を確認しています…</p>}
        {taskId==="hospital_pending_faxes" && selection && <div className="assistant-notice">登録済みの未処理FAX {selection.choices.length}件をまとめて処理します。開始時にもう一度対象を取得し、処理できたものから質問・内容確認へ進みます。{!!selection?.choices.length && <ul>{selection.choices.map(item=><li key={item.key}>{item.label}</li>)}</ul>}</div>}
        {!config?.direct && task?.date && schoolId && <section className="work-day-proposals"><h3>こちらの作業日はいかがですか？</h3>{loadingTargets ? <p role="status">登録された献立と帳票の保存状況から、作業日を確認しています。そのままお待ちください。</p> : selection && !selection.work_days?.length ? <p>この学校には登録済みの献立がありません。月次の「献立・調理手配書を取り込む」から原本を添付してください。</p> : <div className="answer-options">{selection?.work_days?.map((day,index)=><button type="button" key={day.service_date} aria-pressed={serviceDate===day.service_date} onClick={()=>chooseWorkDay(day.service_date)}><strong>{index===0 ? "おすすめ：" : ""}{new Date(day.service_date+"T12:00:00+09:00").toLocaleDateString("ja-JP",{month:"long",day:"numeric",weekday:"short",timeZone:"Asia/Tokyo"})}</strong><span>{day.menu_names.join("・")}</span><small>{day.reason}</small></button>)}</div>}</section>}
        {task?.date && schoolId && <label className="other-work-day">{config?.direct ? "作業日を指定する" : "別の日を指定する"}<input type="date" value={serviceDate} disabled={loadingTargets} onChange={e=>{const day=e.target.value;setServiceDate(day);if(day)void fetchTargets(schoolId,day);else setTargetKeys([]);}}/></label>}
        {task?.date && serviceDate && selection && schoolId && <div className="assistant-notice">{targetKeys.length ? <><strong>この日の献立をまとめて処理します</strong><p>{selection.choices.filter(x=>targetKeys.includes(x.key)).map(x=>x.label).join(" ／ ")}</p><p>作業工程表・動線図・実施価格を一度に確認できます。</p></> : "この日の献立は未登録です。月次の「献立・調理手配書を取り込む」を先に行ってください。"}</div>}
        {selection && !task?.date && task?.target_kind!=="month" && task?.target_kind!=="school" && taskId!=="hospital_pending_faxes" && <fieldset className="target-choices"><legend>{task?.target_kind==="school" ? "学校を選んでください" : taskId==="shift_absence" ? "欠勤する職員を選んでください" : "作業する対象を選んでください"}</legend>{!selection.choices.length && <p className="muted">{task?.target_kind==="menu" && !schoolId ? "学校を選ぶと、登録済みの献立が表示されます。" : "対象がありません。登録内容・対象月を確認してください。"}</p>}{selection.choices.map(choice=><label className="target-choice" key={choice.key}><input type={task?.target_kind==="staff" ? "radio" : "checkbox"} name="target" checked={targetKeys.includes(choice.key)} onChange={e=>{setTargetKeys(keys=>task?.target_kind==="staff" ? [choice.key] : e.target.checked ? [...keys,choice.key] : keys.filter(k=>k!==choice.key));setRequestKey("");}}/><span>{choice.label}</span></label>)}</fieldset>}
        {task?.target_kind==="menu" && !task.date && !!selection?.choices.length && <fieldset className="target-choices"><legend>使う図面を選んでください</legend>{selection.layouts.map(x=><label className="target-choice" key={x.id}><input type="radio" name="layout" value={x.id} checked={layoutId===String(x.id)} onChange={()=>setLayoutId(String(x.id))}/><span>{x.name}（版 {x.version}）</span></label>)}</fieldset>}
        {config?.direct && ready && <section className="assistant-notice">
          <h3>開始前の確認</h3><p>対象　{startTargets || "該当なし"}</p>
          <p>確定承認前の処理　{preparation}</p><p>確定・出力の前に、もう一度内容を確認します。</p>
        </section>}
        <div className="assistant-footer"><div><p className="muted">{ready ? "開始後は、画面に届く質問への回答と内容の確認だけで進みます。" : loadingTargets ? "対象を確認しています。" : config?.missing.length && task?.requires_agent!==false ? "管理者の接続設定を待っています。" : task?.domain==="school-lunch" && !schoolId ? "学校を選んでください。" : taskId==="shift_absence" && !targetKeys.length ? "欠勤する職員を選んでください。" : "提案または一覧から対象を選んでください。"}</p></div><button className="primary" disabled={busy || !!pendingCreate || !ready || loadingTargets}>この内容で始める</button></div>
        {task && <button type="button" className="quiet retry-targets" disabled={loadingTargets || busy} onClick={()=>fetchTargets()}>対象を再読み込み</button>}
      </form>}
    </section>}
    {selected && <section className="assistant-panel active-work" aria-label="進行中の作業"><div className="panel-heading history-entry"><div><p className="eyebrow">{selected.domains.map(id=>labels[id]).join(" ／ ")}</p><h2>{selected.instruction}</h2></div><span className={selected.status==="completed" ? "status-tag complete" : terminal ? "status-tag neutral" : "status-tag"}>{adminView ? awaitingReview || hasFaxReview ? "内容の確認待ち" : states[selected.status] || selected.status : businessLabels[view!.state]}</span>{removeButton(selected)}</div>
      {!!selected.task_inputs?.targets?.length && <p className="context-strip">対象：{selected.task_inputs.targets.map(x=>x.label).join(" ／ ")}</p>}
      <div className={terminal ? "next-action finished" : "next-action"} role="status"><span className="next-action-marker" aria-hidden="true">{selected.status==="completed" ? "✓" : needsAnswer || awaitingReview || awaitingSource || hasFaxReview ? "?" : "…"}</span><div><h3>{nextTitle}</h3><p>{(!adminView || issues.length>0) ? view!.message : selected.status==="completed" ? selected.artifacts?.length ? "保存・出力が終わりました。下の完成ファイルを確認できます。" : "確認が完了しました。内容は下の確認結果と履歴で見ることができます。" : selected.status==="rolled_back" ? "この依頼で行った変更は戻しました。実行履歴は残っています。" : selected.status==="stopped" ? "これ以上の処理は行いません。変更も戻したい場合は「開始前に戻す」を選んでください。" : selected.status==="stopping" ? "追加の業務書込みを停止しました。接続先の停止と利用料金を確認しています。" : awaitingSource ? "選択した学校・対象月の原本を添付してください。" : awaitingReview || hasFaxReview ? "結果を確認し、そのまま進めるか、訂正したい箇所を教えてください。" : needsAnswer ? "回答すると、続きの作業を自動で進めます。" : selected.status==="budget_reached" ? "作業は未完了です。管理画面で利用上限を確認してください。" : ["stop_pending","rollback_stop_pending"].includes(selected.status) ? "業務の書込みは停止済みです。「停止を再確認する」で、接続先の停止を確認できます。" : attention ? "処理は完了していません。下の理由を確認してください。" : "この画面でお待ちください。確認が必要になったら質問が表示されます。"}</p>{adminView && attentionReason && <p className="attention-reason">{attentionReason}</p>}</div></div>
      {issues.length>0 && <section className="assistant-notice" aria-label="修正が必要な注文">
        <h3>修正が必要な注文</h3>
        <ul>{issues.map((issue,index)=><li key={index}>{issue.target} — {issue.reason}</li>)}</ul>
        {config && view?.block_id && !terminal && view.menu_names?.map(name=>
          <form key={JSON.stringify([selected.id,view.block_id,name])} onSubmit={event=>registerMissingMenu(event,name)}>
            <h4>修正案　「{name}」を付け合わせとして登録</h4>
            <p>{config.direct ? "通常のメニューマスターに新規登録します。同じ品名を使うほかの注文にも適用されます。" : "この依頼の試用コピーにだけ登録します。通常のメニューは変更しません。"}</p>
            <label>1人前数量<input type="number" name="quantity" required min="0.001" max="10000" step="any"/></label>
            <label>単位<select name="unit" required defaultValue=""><option disabled value="">選択してください</option><option value="g">g</option><option value="cut">切</option><option value="count">個</option></select></label>
            <label>確認した資料・担当者<input name="reason" required maxLength={1000} placeholder="献立表など"/></label>
            <button className="primary" disabled={busy || controlling} type="submit">{config.direct ? "メニューマスターに登録して続行" : "試用コピーに登録して続行"}</button>
          </form>)}
        {controlNotice && !adminView && <p role="status">{controlNotice}</p>}
        {menuIssue && (!view?.menu_names?.length || issues.some(i=>i.kind==="menu")) && (config?.direct ? <>
          <p>対象日の月次メニューを開き、不足項目を修正してください。未登録の付け合わせはメニューマスターの「新規追加」で登録できます。</p>
          {Object.entries({"/menus":"月次メニュー","/menu-rules":"メニュールール","/menu-masters":"メニューマスター"}).map(([path,label])=>
            <button type="button" key={path} onClick={()=>setMenuEditor({id:selected.id,path})}>{label}をここで開く</button>)}
          {menuEditor?.id===selected.id && <section>
            <iframe title="注文の献立設定" src={menuEditor.path} style={{width:"100%",height:"65vh",border:0}}/>
            <button type="button" disabled={busy || controlling} onClick={()=>{setMenuEditor(null);void control("reconcile-business");}}>保存内容を再確認して続行</button>
            <button type="button" onClick={()=>setMenuEditor(null)}>閉じる</button>
          </section>}
        </> : config && <p>試用コピーの献立情報が不足しています。通常のメニューは変更せず、品名・1人前数量・単位を献立表や担当者に確認してください。{adminView ? "一人量の不足は下の「試用コピー専用の仮一人量」で登録し、「仮登録して再開」を押してください。" : "この依頼の担当者に、試用コピーの献立設定の確認を依頼してください。"}</p>)}
        {issues.some(i=>i.kind==="quantity") && <p>FAX原本と対象行の数量を照合してください。編集用シートで数字を訂正し、注文がないと確認できたセルだけ「空欄を確認」を選び、「確認案に訂正を反映」を押してください。訂正後に「この内容で確定へ進む」を押すと、同じ依頼を続行します。</p>}
        {issues.some(i=>i.kind==="validation") && <p>対象注文の原本と保存内容を照合し、エラーが出た工程を管理者に伝えてください。</p>}
        {!terminal && !issues.some(i=>i.kind==="quantity") && <button type="button" disabled={busy || controlling} onClick={()=>control("reconcile-business")}>修正済みの内容を再照合して続行</button>}
      </section>}
      {terminal && renderArtifacts()}
      {adminView && <p>使用額 {dollars(selected.spent)}</p>}
      {needsAnswer && <section className="answer-panel" aria-label="エージェントからの質問"><p className="process-question-progress" hidden={!question?.process_context}>{question?.process_context?.kind?.startsWith("execution.") ? "時刻・担当者・作業区分の確認" : "調理方法・作業場所の確認"}：{question?.process_context?.answered} / {question?.process_context?.total}{question?.process_context?.kind?.startsWith("execution.") ? "項目" : "工程"}</p><h3>{question?.text || latestAgentText || "確認事項への回答をお願いします"}</h3>{question?.question_map ? <DrawingQuestion key={selected.id+question.question_id} runId={selected.id} questionId={question.question_id!} map={question.question_map} busy={busy || replyPending} onAnswer={option=>act(async()=>{await submitReply({message:option,question_id:question.question_id,option});await refreshAfterCommand(selected.id);})}/> : <><div className="answer-options">{question?.options?.map(option=><button disabled={busy || replyPending} key={option} onClick={()=>act(async()=>{await submitReply({message:option,question_id:question.question_id,option});await refreshAfterCommand(selected.id);})}>{option}</button>)}</div>{question?.process_context?.kind!=="grouping" && <form onSubmit={e=>{e.preventDefault();act(async()=>{const accepted=await submitReply({message:reply,question_id:question?.question_id});if(accepted)setReply("");await refreshAfterCommand(selected.id);});}}><label>{question?.options?.length ? "文章でも回答できます" : "回答"}<textarea value={reply} disabled={busy || replyPending} onChange={e=>setReply(e.target.value)} placeholder="ここに回答を入力してください" required/></label><button className="primary" disabled={busy || replyPending || !reply.trim()}>回答して続ける</button></form>}</>}</section>}
      {awaitingSource && <form key={selected.id} className="answer-panel" onSubmit={e=>{e.preventDefault();act(async()=>{if(!source || !sourceChecked)throw new Error("原本の学校・対象月を確認してください");const form=new FormData();form.append("file",source);form.append("domain","school-lunch");form.append("binding",JSON.stringify({facility_id:String(selected.task_inputs!.inputs!.facility_id),month:selected.task_inputs!.inputs!.month}));await assistantApi.post(`/assistant-trial/runs/${selected.id}/sources`,form);const accepted=await submitReply({message:"選択した学校・対象月と原本を照合しました。",question_id:selected.pending_question?.question_id});if(accepted && selectedId.current===selected.id){setSource(null);setSourceChecked(false);}await refreshAfterCommand(selected.id);});}}><label>献立・調理手配書の原本<input type="file" accept=".pdf,.xls,.xlsx" required disabled={busy || replyPending} onChange={e=>{setSource(e.target.files?.[0] || null);setSourceChecked(false);}}/></label><p>学校：{selected.task_inputs?.targets?.[0]?.label} ／ 対象月：{selected.task_inputs?.inputs?.month}</p><label className="check-line"><input type="checkbox" checked={sourceChecked} required disabled={busy || replyPending} onChange={e=>setSourceChecked(e.target.checked)}/>原本の学校・対象月が、表示内容と一致しています</label><button className="primary" disabled={busy || replyPending || !source || !sourceChecked}>原本を添付して続ける</button></form>}
      {selected.task_review && <div className="result-archive"><section className="review-panel" key={selected.task_review.id} aria-label="結果の確認と承認"><h3>{awaitingReview ? "作成した内容" : "確認した内容"}</h3><p>{selected.task_review.summary}</p>{selected.lunch_review && <section className="evidence"><h4>食材ごとの当日の実績</h4><ResultView value={selected.lunch_review} expanded/></section>}{selected.shift_review ? <ShiftReview value={selected.shift_review}/> : selected.task_review.evidence.filter(entry=>!selected.lunch_review || entry.operation!=="lunch_get_process").map((entry,i)=><section className="evidence" key={i}><h4>{({shift_get_run:"勤務表",shift_get_validation:"人員不足・勤務制約",shift_get_constraints:"希望休・勤務条件",shift_get_staff:"職員",shift_get_demands:"必要人数",shift_get_workdays:"勤務日",shift_get_settings:"勤務設定",shift_get_period:"勤務期間",lunch_get_menus:"献立",lunch_get_process:"調理工程",lunch_get_schedules:"工程表",lunch_get_routes:"動線図",lunch_get_procurement:"必要量・在庫・発注案",lunch_get_price_source:"実施価格の計算入力",lunch_get_price_result:"実施価格",lunch_get_price_quantities:"原本の1人量",lunch_get_source_document:"原本の抽出結果",lunch_get_source_review:"原本の照合結果",hospital_get_recognition_review:"原本セルと認識値",hospital_get_fax:"FAXの状態",hospital_get_workflow:"確定注文の状態"} as Record<string,string>)[entry.operation] || "業務情報"}</h4><ResultView value={entry.data} expanded/></section>)}
        {!selected.shift_review && !!selected.task_review.actions.length && <section className="evidence"><h4>承認後に保存する内容</h4>{selected.task_review.actions.map((action,i)=><ResultView key={i} value={action.parameters.body} expanded/>)}</section>}
        {awaitingReview && <div className="review-decisions"><section className="approval-choice"><h4>この内容でよければ</h4><p className="muted">{selected.task_id==='shift_check'?'検査結果の確認を完了します。勤務表・条件は変更しません。':selected.task_id==='shift_export'?'確定済み勤務表を変更せずExcelを出力します。':'確認した内容で保存・出力へ進みます。'}</p><button className="primary" disabled={busy || decisionPending} onClick={()=>taskDecision(true)}>この内容で進める</button></section>{!budgetPaused && <form className="correction-panel" onSubmit={e=>{e.preventDefault();taskDecision(false);}}><label>訂正してほしい箇所<textarea value={reviewMessage} disabled={busy || decisionPending} onChange={e=>setReviewMessage(e.target.value)} placeholder="訂正が必要なときだけ入力してください" required/></label><button disabled={busy || decisionPending || !reviewMessage.trim()}>訂正を依頼する</button></form>}</div>}
        {selected.shift_review && awaitingReview && !['shift_check','shift_export'].includes(selected.task_id??'') && <p className="assistant-notice">承認すると、この勤務表を確定してExcelを出力します。</p>}
        {!awaitingReview && <p className="muted">{({awaiting_approval:"処理状態の確認が必要です",approved:"承認済み",needs_correction:"訂正を依頼しました",stale:"元データが変わったため、再確認が必要です"} as Record<string,string>)[selected.task_review.state]}</p>}
        {selected.task_review.decision?.message && <p>{selected.task_review.decision.message}</p>}
      </section></div>}
      {(selected.fax_page?.summary.total??0)>0 && resourcePages('fax')}
      {!!selected.fax_items?.length && <section className="fax-list">
        <h3>FAXの処理状況 <small>{(selected.fax_page?.summary.states.completed??selected.fax_items.filter(fax=>fax.state==="completed").length)} / {(selected.fax_page?.summary.total??selected.fax_items.length)}件完了</small></h3>
        {[...selected.fax_items].sort((a,b)=>Number(b.state==="awaiting_approval")-Number(a.state==="awaiting_approval")).map(fax=>{
          const correctionKey=faxCorrectionKey(selected.id,fax);
          const previewKey=JSON.stringify([selected.id,fax.fax_id]);
          const previewOpen=!closedFaxPreviews.has(previewKey);
          const formId=`fax-sheet-${fax.fax_id}`;
          const correction=corrections[correctionKey] || "";
          const editable=(fax.state==="awaiting_approval" || fax.state==="needs_correction") &&
            (selected.status==="running" && !budgetPaused || selected.status==="budget_reached" && budgetPaused);
          const editing=editable && !readOnlyFaxes.has(correctionKey);
          const dirty=editing && dirtyFaxes.has(correctionKey);
          const blankChecks=(fax.review?.sheet.quantity_ocr_review ?? []).filter(item =>
            !item.confirmed_blank && !String(fax.review?.sheet.rows?.[item.row_index]?.[item.col_index] ?? "").trim());
          const issues=new Set(fax.review?.quantity_review?.cell_issues.map(issue=>`${issue.row_index}-${issue.column_index}`));
          return <article key={correctionKey} className="fax-item">
            <h4>{fax.snapshot.name}</h4>
            <p>{fax.snapshot.facility} ／ {fax.snapshot.week} ／ {({pending:"処理待ち",processing:"読み取り中",ready:"内容を照合中",awaiting_approval:"内容を確認してください",approved:"確定処理中",needs_correction:"訂正中",completed:"注文確定済み",blocked:"要確認"} as Record<string,string>)[fax.state] || fax.state}</p>
            {fax.review && <>
              <p>{fax.review.summary}</p>
              <div className="fax-sheet-tools" role="group" aria-label="数量シートの操作">
                <button type="button" aria-expanded={previewOpen}
                  onClick={()=>setClosedFaxPreviews(keys=>toggleFaxFlag(keys,previewKey,previewOpen))}>
                  {previewOpen ? "原本プレビューを閉じる" : "原本PDFを開く"}
                </button>
                {editable && !editing && <button type="button" disabled={busy || decisionPending}
                  onClick={()=>{
                    setReadOnlyFaxes(keys=>toggleFaxFlag(keys,correctionKey,false));
                    setClosedFaxPreviews(keys=>toggleFaxFlag(keys,previewKey,false));
                  }}>原本と照合して直接訂正</button>}
                {editing && <>
                  <button type="submit" form={formId} disabled={busy || decisionPending || !dirty}>確認案に訂正を反映</button>
                  <button type="button" disabled={busy} onClick={()=>{
                    setDirtyFaxes(keys=>toggleFaxFlag(keys,correctionKey,false));
                    setReadOnlyFaxes(keys=>toggleFaxFlag(keys,correctionKey,true));
                  }}>取り消す</button>
                </>}
              </div>
              <div className={previewOpen ? "fax-review-layout with-preview" : "fax-review-layout"}>
              {previewOpen && <FaxSourcePreview
                path={`/assistant-trial/runs/${selected.id}/faxes/${fax.fax_id}/preview/${fax.review.id}`}
                hasEvidence={Boolean(fax.review.selected_ocr_result_id || fax.review.sheet.selected_ocr_result_id || fax.review.sheet.base_evidence_run_id)} />}
              <form id={formId} onSubmit={event=>void editFax(event,fax)} onChange={event=>{
                const changed=[...event.currentTarget.querySelectorAll<HTMLInputElement>('input[name^="cell-"]')]
                  .some(input=>input.value!==input.defaultValue) ||
                  Boolean(event.currentTarget.querySelector('input[name^="blank-"]:checked'));
                setDirtyFaxes(keys=>toggleFaxFlag(keys,correctionKey,changed));
              }}>
                <h4>読み取った数量</h4>
                {blankChecks.length>0 && editable && <p>原本と照合し、数量を入力するか「空欄を確認」にチェックして「確認案に訂正を反映」を押してください。</p>}
                <div className="sheet"><table><thead><tr>{(fax.review.sheet.header || fax.review.sheet.fields || []).map((cell,i)=><th key={i}>{String(cell ?? "")}</th>)}</tr></thead>
                <tbody>{fax.review.sheet.rows?.map((row,i)=><tr key={i}>{row.map((cell,j)=>{
                  const field=fax.review!.sheet.fields?.[j];
                  const review=fax.review!.sheet.quantity_ocr_review?.find(item=>item.row_index===i && item.col_index===j);
                  return <td key={j}>{editing && (String(field ?? "").startsWith("qty.") || field==="remarks")
                    ? <input name={`cell-${i}-${j}`} aria-label={`${i+1}行目 ${fax.review!.sheet.header?.[j] ?? field}`} defaultValue={String(cell ?? "")} disabled={busy}/>
                    : String(cell ?? "")}{issues.has(`${i}-${j}`) && <small> 要確認</small>}
                    {review && !String(cell ?? "").trim() && (review.confirmed_blank ? <small>空欄確認済み</small> :
                      editing && <label><input type="checkbox" name={`blank-${i}-${j}`}
                        aria-label={`${i+1}行目 ${fax.review!.sheet.header?.[j] ?? field} 空欄を確認`}
                        disabled={busy}/>空欄を確認（読取：{review.raw_text}）</label>)}</td>;
                })}</tr>)}</tbody></table></div>
              </form>
              </div>
              {editable && <button disabled={busy || decisionPending || dirty} onClick={()=>restoreFaxSource(fax)}>確認案を元のシートに戻す</button>}
              {fax.state==="awaiting_approval" && editable && <>
                <button className="primary" disabled={busy || decisionPending || dirty || blankChecks.length>0} onClick={()=>decide(fax,true)}>この内容で確定へ進む</button>
                {!budgetPaused && !faxReviewOnly && <section className="correction-panel"><h4>訂正してほしい箇所がある</h4>
                  <label>訂正内容<textarea value={correction} disabled={busy || decisionPending} onChange={e=>setCorrections(c=>({...c,[correctionKey]:e.target.value}))}/></label>
                  <button disabled={busy || decisionPending || dirty || !correction.trim()} onClick={()=>decide(fax,false)}>訂正を依頼する</button>
                </section>}
              </>}
            </>}
            {fax.decision?.message && <p>{fax.decision.message}</p>}
          </article>;
        })}
      </section>}
      {!terminal && renderArtifacts()}
      {!adminView && <div className="assistant-footer"><span className="muted">作業一覧へ戻っても、この作業は引き続き確認できます。</span><button className="primary" onClick={newTask}>{terminal || selected.status==="rollback_stop_pending" ? "別の作業を始める" : "作業一覧に戻る"}</button></div>}
      <details className="conversation-history"><summary>これまでのやり取り{messages?.length ? `（${messages.length}件）` : ""}</summary><div role="log">{messages?.map(message=><div className={message.role==="user" ? "chat-bubble user-message" : "chat-bubble"} key={message.id}><strong>{message.role==="user" ? "あなた" : "エージェント"}</strong><p>{message.text}</p></div>)}</div></details>
      {budgetPaused && <section className="assistant-notice"><h3>{view!.title}</h3>{adminView && <p>{view!.message}</p>}<button disabled={busy || controlling} onClick={()=>control("reconcile-business")}>承認済みの作業を続ける</button></section>}
      {adminView && selected.status==="reconciliation_required" && !budgetPaused && !faxReviewOnly && !canReopenFaxes && <button className="primary" disabled={controlling || busy} onClick={()=>control("resume")}>保存済みの結果を確認して再開</button>}
      {adminView && canReopenFaxes && <button className="primary" disabled={controlling || busy} onClick={()=>control("resume-fax-review")}>追加AIなしで確認案を開く</button>}
      {adminView && selected.native_upgrade && !terminal && !faxReviewOnly && !canReopenFaxes && <section className="assistant-notice"><h3>業務APIの修正版があります</h3>
        {Object.entries(selected.native_upgrade.current_sources).map(([domain,source])=><p key={domain}>{labels[domain] || domain}：{selected.native_upgrade?.previous_sources[domain].source_revision.slice(0,8)} → {source.source_revision.slice(0,8)}</p>)}
        <p>開始時の版・処理履歴は保持します。原本と保存済みデータを引き継ぎ、結果未確定の更新は再送しません。</p>
        <button disabled={busy || controlling} onClick={()=>control("upgrade-native")}>修正版へ引き継いで再開</button></section>}
      {adminView && selected.business?.state==="checking" && <section className="assistant-notice"><h3>管理者による確認が必要な業務</h3>{selected.events?.filter(event=>event.kind==="business_support").slice(-1).map(event=><p key={event.id}>{event.payload.message}</p>)}<button disabled={busy || controlling} onClick={()=>control("reconcile-business")}>業務結果を再照合する</button><p>結果未確定の更新は再送せず、保存済みの証跡を確認します。</p></section>}
      {(adminView || budgetPaused) && controlNotice && <p className="assistant-notice" role="status" aria-live="polite">{controlNotice}</p>}
      {selected.provisional_menu_amount && <p role="status" className="assistant-notice">検証専用の仮設定：{selected.provisional_menu_amount.name} {selected.provisional_menu_amount.quantity}{selected.provisional_menu_amount.unit}（実運用の値は未確認）</p>}
      {selected.trial_area_names && <p role="status">試用注文 {selected.trial_area_names.order_id} の表示名：{Object.entries(selected.trial_area_names.names).map(([id,name])=>`${id} → ${name}`).join("、")}</p>}
      {selected.trial_invoice_columns && <p role="status">試用注文 {selected.trial_invoice_columns.order_id} の納品書列：{selected.trial_invoice_columns.invoice_columns.filter(c=>c.source==="quantity").map(c=>c.name).join("、")}</p>}
      {adminView && !config?.direct && selected.task_id==="hospital_pending_faxes" && (!terminal || selected.status==="completed") && <form className="assistant-notice" onSubmit={registerTrialInvoiceColumns}>
        <h3>保存済み注文の納品書列訂正</h3>
        <label>納品書訂正のコピー注文ID<input required value={trialInvoiceOrder} onChange={event=>setTrialInvoiceOrder(event.target.value)}/></label>
        <label>原本・保存シートを照合した列定義（JSON）<textarea required value={trialInvoiceReview} onChange={event=>setTrialInvoiceReview(event.target.value)}/></label>
        <label>納品書列訂正の根拠<input required maxLength={1000} value={trialInvoiceReason} onChange={event=>setTrialInvoiceReason(event.target.value)}/></label>
        <button disabled={busy || controlling} type="submit">{selected.status==="completed" ? (selected.native_upgrade ? "修正版で納品書だけ再出力" : "納品書だけ再出力") : (selected.native_upgrade ? "修正版で納品書列を訂正して再開" : "納品書列を訂正して再開")}</button>
      </form>}
      {adminView && !config?.direct && selected.task_id==="hospital_pending_faxes" && !terminal && <form className="assistant-notice" onSubmit={registerTrialAreaNames}>
        <h3>試用注文のエリア表示名</h3>
        <label>コピー注文ID<input required value={trialAreaOrder} onChange={event=>setTrialAreaOrder(event.target.value)}/></label>
        <label>列IDと表示名（JSON）<textarea required value={trialAreaNames} onChange={event=>setTrialAreaNames(event.target.value)}/></label>
        <label>承認された対応の根拠<input required maxLength={1000} value={trialAreaReason} onChange={event=>setTrialAreaReason(event.target.value)}/></label>
        <button disabled={busy || controlling} type="submit">表示名を登録して再開</button>
      </form>}
      {adminView && !config?.direct && selected.task_id==="hospital_pending_faxes" && !terminal && <form className="assistant-notice" onSubmit={registerTrialMenuAmount}>
        <h3>試用コピー専用の仮一人量</h3>
        <label>品名<input required maxLength={200} value={trialMenu.name} onChange={event=>setTrialMenu({name:event.target.value})}/></label>
        <label>一人量<input required type="number" min="0.001" max="10000" step="any" value={trialMenu.quantity} onChange={event=>setTrialMenu({quantity:event.target.value})}/></label>
        <label>単位<select value={trialMenu.unit} onChange={event=>setTrialMenu({unit:event.target.value})}><option value="g">g</option><option value="cut">切</option><option value="count">個</option></select></label>
        <p>実運用の一人量は未確認・検証専用</p>
        <button disabled={busy || controlling} type="submit">仮登録して再開</button>
      </form>}
      {adminView && <div className="work-controls"><button disabled={controlling || terminal || selected.status==="stopping"} onClick={()=>control("stop")}>{controlling ? "操作結果を確認中…" : ["stop_pending","rollback_stop_pending"].includes(selected.status) ? "停止を再確認する" : "作業を停止する"}</button>{!config?.direct && <button className="quiet" disabled={controlling || ["rolled_back","rollback_stop_pending"].includes(selected.status)} onClick={()=>setConfirmRollback(true)}>開始前に戻す</button>}{adminView && <button onClick={()=>control("refresh-usage")} disabled={busy}>料金を再取得</button>}</div>}
      {adminView && confirmRollback && <div className="rollback-confirmation" role="alert"><h3>この依頼の変更を、開始前へ戻しますか？</h3><p>処理を停止し、この依頼で保存した内容を戻します。履歴と利用料金は残ります。</p><div className="answer-options"><button className="danger" disabled={controlling} onClick={()=>control("rollback")}>開始前へ戻す</button><button disabled={controlling} onClick={()=>setConfirmRollback(false)}>キャンセル</button></div></div>}
      {adminView && <details className="technical-details"><summary>処理の詳細</summary><ol>{selected.events?.map(event=><li key={event.id}>{event.kind==="agent.message" ? event.payload.content?.filter((c:any)=>c.type==="text").map((c:any,i:number)=><p key={i}>{c.text}</p>) : event.kind==="tool_result" ? <p>{event.payload.tool}：{event.payload.result?.error || event.payload.result?.question || (event.payload.result?.ok===false ? "APIが処理を拒否しました" : "実行結果を記録しました")}</p> : event.kind==="completion_evidence" ? <p>{event.payload.summary}</p> : ["notice","error","operator_reply","rollback"].includes(event.kind) ? <p>{event.payload.message || event.payload.notice}</p> : null}</li>)}</ol></details>}
      <RunEventHistory key={`history:${selected.id}`} runId={selected.id} admin={adminView} />
    </section>}
    <details className="assistant-panel history-panel" open={adminView || config?.history_cleanup}><summary>作業の履歴 <span>{runs.length}件{history.hasNext?"（続きあり）":""}</span></summary>
      <label>表示する依頼<select value={history.unfinished?"unfinished":"all"} disabled={history.loading}
        onChange={event=>void history.filter(event.target.value==="unfinished").catch(showError)}><option value="all">すべて</option><option value="unfinished">未完了のみ</option></select></label>

      {config?.history_cleanup && runs.length > 1 && <button className="quiet" disabled={busy}
        onClick={() => removeHistory(runs)}>このページの履歴を一括削除（{runs.length}件）</button>}
      {!runs.length && <p className="muted">該当する依頼はありません。</p>}
      <ul>{runs.map((run:AssistantRunSummary)=><li className="history-entry" key={run.id}><button className="history-row" disabled={busy} onClick={()=>openRun(run.id)}><span><strong>{run.instruction}</strong><small>{run.domains.map(id=>labels[id]).join(" ／ ")}</small></span><span className="status-tag">{adminView ? states[run.status] || run.status : businessLabels[businessProgress(run).state]}{adminView ? ` · ${run.provider==="gemini"?"Gemini・概算":"Claude・定価換算"} ${dollars(run.spent)}` : ""}</span></button>
        {removeButton(run)}
      </li>)}</ul>
      <button disabled={history.loading||!history.hasPrevious} onClick={()=>void history.previous().catch(showError)}>新しい100件</button>
      <button disabled={history.loading||!history.hasNext} onClick={()=>void history.next().catch(showError)}>以前の100件</button>
      <button disabled={history.loading} onClick={()=>void history.refresh(true).catch(showError)}>最新の依頼へ</button>
    </details>
    <p className="trial-footnote">{config?.direct ? "通常業務に保存した内容は、各業務の画面で確認できます。" : "試用中の変更は、この依頼専用のコピーに保存されます。"}</p>
  </main>;
}
export default function AssistantPage(){return <AssistantScreen/>;}
