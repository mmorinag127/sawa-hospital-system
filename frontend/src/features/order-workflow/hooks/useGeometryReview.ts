import { type KeyboardEvent, type MouseEvent, useEffect, useMemo, useRef, useState } from "react";
import type { WorkflowV2, OrderVersion, OrderDetail, PreSaveChecks, PreSaveStatus, QuadReviewPayload, HeaderAxisReviewPayload, RecognitionReviewPayload, RowAxisReviewPayload, FacilitySuggestionCandidate, ContextSuggestion, OcrResult, InspectionPayload, SheetPayload, OcrNumericCellItem, SheetAutoEditPatch, SheetAutoEditResult, SheetAnomalyWarning, TargetCellMapItem, OverlayBox, ConfidenceDisplayMode, Step3LayoutMode, OcrPreviewMode, OcrRunMode, OutputPreviewType, OutputPreview, LlmPromptPreset, FacilityOption, FacilityTemplateStatus, ExpandedCellCopyMode, FacilityTemplateColumn, WeekOption, WorkflowRevisionToken } from "../../../features/orders/workflowTypes";
import { emptyContext, defaultSheet, DEFAULT_HEADER_AXIS_REQUEST_TIMEOUT_MS, WORKFLOW_READ_PENDING_MESSAGE, CANONICAL_SOURCE_READ_TIMEOUT_MS, MAX_HEADER_AXIS_REQUEST_TIMEOUT_MS, MIN_HEADER_AXIS_REQUEST_TIMEOUT_MS, baseStepLabels, HAKODATE_REVIEW_CANVAS, AI_REVIEW_REQUEST_TIMEOUT_MS, recognitionReviewReason } from "../constants";
import { apiClient, hasActiveSessionAuthHeader } from "../../../services/apiClient";
import { resolveCanonicalFacility, canonicalFacilityResolutionMessage, isPositiveWorkflowRevision, sameRecordedValue, sameQuadOverrideSource, workflowRevisionTokenFromRead } from "../../../features/orders/workflowContracts";
import { formatJson, weekValueFromRange, weekRangeFromValue, describeWorkflowBlocker, stateLabel, formatFacilityLabel, contextSuggestionWeekValue, stepIndexForState, normalizeExpandedCellCopyMode, formatApiError } from "../helpers/formatting";
import type { WorkflowRuntime } from "../runtime";

export function useGeometryReview(runtime: WorkflowRuntime) {

  const [storedQuadReview, setQuadReview] = useState<QuadReviewPayload | null>(null);
  const [quadReviewLoading, setQuadReviewLoading] = useState(false);
  const [quadReviewMessage, setQuadReviewMessage] = useState("");
  const [manualQuadMode, setManualQuadMode] = useState(false);
  const [manualQuadPoints, setManualQuadPoints] = useState<number[][]>([]);
  const [faxRotation, setFaxRotation] = useState<0 | 180 | null>(null);
  const [storedHeaderAxisReview, setHeaderAxisReview] = useState<HeaderAxisReviewPayload | null>(null);
  const [headerAxisLoading, setHeaderAxisLoading] = useState(false);
  const [headerAxisMessage, setHeaderAxisMessage] = useState("");
  const [headerAxisXs, setHeaderAxisXs] = useState<number[]>([]);
  const [draggingHeaderAxisIndex, setDraggingHeaderAxisIndex] = useState<number | null>(null);
  const [headerAxisTimeoutSeconds, setHeaderAxisTimeoutSeconds] = useState(
    String(DEFAULT_HEADER_AXIS_REQUEST_TIMEOUT_MS / 1000),
  );
  const [selectedHeaderAxisIndex, setSelectedHeaderAxisIndex] = useState<number | null>(null);
  const [headerAxisAddMode, setHeaderAxisAddMode] = useState(false);
  const [storedRowAxisReview, setRowAxisReview] = useState<RowAxisReviewPayload | null>(null);
  const [rowAxisLoading, setRowAxisLoading] = useState(false);
  const [rowAxisMessage, setRowAxisMessage] = useState("");
  const [rowAxisYs, setRowAxisYs] = useState<number[]>([]);
  const [rowDayBoundaries, setRowDayBoundaries] = useState<string[]>([]);
  const [draggingRowAxisIndex, setDraggingRowAxisIndex] = useState<number | null>(null);
  const [selectedRowAxisIndex, setSelectedRowAxisIndex] = useState<number | null>(null);
  const [rowAxisAddMode, setRowAxisAddMode] = useState(false);
  const invokeCaptureAxisOwner = ((...args: any[]) => {
    const { sheetEditGenerationRef, capturePageOwner, editorVersion } = runtime;
    const captureAxisOwner = (axis:"header"|"row") => ({...capturePageOwner(),editorGeneration:editorVersion(axis).generation,sheetGeneration:sheetEditGenerationRef.current});
    return captureAxisOwner(...args as Parameters<typeof captureAxisOwner>);
  }) as WorkflowRuntime["captureAxisOwner"];

  const invokeOwnsAxisInput = ((...args: any[]) => {
    const { sheetEditGenerationRef, ownsPageInput, captureAxisOwner, editorVersion } = runtime;
    const ownsAxisInput = (axis:"header"|"row",own:ReturnType<typeof captureAxisOwner>) => ownsPageInput(own)
    && own.editorGeneration===editorVersion(axis).generation && own.sheetGeneration===sheetEditGenerationRef.current;
    return ownsAxisInput(...args as Parameters<typeof ownsAxisInput>);
  }) as WorkflowRuntime["ownsAxisInput"];

  const invokeCaptureQuadOwner = ((...args: any[]) => {
    const { router, orderId, quadContextGenerationRef, sheetEditGenerationRef, effectiveSelectedDocumentId, quadAuth, workingInputGenerationRef, editorVersion } = runtime;
    const captureQuadOwner = () => ({
    context:{orderId,documentId:effectiveSelectedDocumentId,route:router.asPath}, generation:quadContextGenerationRef.current,
    auth:quadAuth(), editorGeneration:editorVersion("quad").generation,
    sheetGeneration:sheetEditGenerationRef.current,
    inputGeneration:workingInputGenerationRef.current,
  });
    return captureQuadOwner(...args as Parameters<typeof captureQuadOwner>);
  }) as WorkflowRuntime["captureQuadOwner"];

  const invokeOwnsQuadContext = ((...args: any[]) => {
    const { orderId, quadContextGenerationRef, quadAliveRef, quadContextRef, quadAuth, captureQuadOwner } = runtime;
    const ownsQuadContext = (own:ReturnType<typeof captureQuadOwner>) => quadAliveRef.current
    && own.auth!==null && own.auth===quadAuth() && own.generation===quadContextGenerationRef.current
    && own.context.orderId===quadContextRef.current.orderId && own.context.documentId===quadContextRef.current.documentId
    && own.context.route===quadContextRef.current.route;
    return ownsQuadContext(...args as Parameters<typeof ownsQuadContext>);
  }) as WorkflowRuntime["ownsQuadContext"];

  const invokeOwnsQuadInput = ((...args: any[]) => {
    const { sheetEditGenerationRef, workingInputGenerationRef, captureQuadOwner, ownsQuadContext, editorVersion } = runtime;
    const ownsQuadInput = (own:ReturnType<typeof captureQuadOwner>) => ownsQuadContext(own)
    && own.editorGeneration===editorVersion("quad").generation && own.sheetGeneration===sheetEditGenerationRef.current
    && own.inputGeneration===workingInputGenerationRef.current;
    return ownsQuadInput(...args as Parameters<typeof ownsQuadInput>);
  }) as WorkflowRuntime["ownsQuadInput"];

  const invokeGetHeaderAxisTimeoutMs = ((...args: any[]) => {
        const getHeaderAxisTimeoutMs = () => {
    const seconds = Number(headerAxisTimeoutSeconds);
    const normalizedSeconds = Number.isFinite(seconds) && seconds > 0
      ? seconds
      : DEFAULT_HEADER_AXIS_REQUEST_TIMEOUT_MS / 1000;
    return Math.min(
      MAX_HEADER_AXIS_REQUEST_TIMEOUT_MS,
      Math.max(MIN_HEADER_AXIS_REQUEST_TIMEOUT_MS, Math.round(normalizedSeconds * 1000)),
    );
  };
    return getHeaderAxisTimeoutMs(...args as Parameters<typeof getHeaderAxisTimeoutMs>);
  }) as WorkflowRuntime["getHeaderAxisTimeoutMs"];

  const invokeGetHeaderAxisExpectedCount = ((...args: any[]) => {
    const { headerAxisReview } = runtime;
    const getHeaderAxisExpectedCount = () => {
    const evidence = headerAxisReview?.axis_evidence;
    if (!evidence || typeof evidence !== "object") return 0;
    const direct = Number((evidence as Record<string, unknown>).template_x_count);
    if (Number.isFinite(direct) && direct > 0) return Math.round(direct);
    const templateXs = (evidence as Record<string, unknown>).template_xs;
    if (Array.isArray(templateXs) && templateXs.length > 0) return templateXs.length;
    return 0;
  };
    return getHeaderAxisExpectedCount(...args as Parameters<typeof getHeaderAxisExpectedCount>);
  }) as WorkflowRuntime["getHeaderAxisExpectedCount"];

  const invokeLoadQuadReview = ((...args: any[]) => {
    const { orderId, quadReadGenerationRef, quadAliveRef, quadSourceRef, captureQuadOwner, ownsQuadContext, ownsQuadInput, canAdoptReadEditorInput } = runtime;
    const loadQuadReview = async () => {
    const own=captureQuadOwner(), request=++quadReadGenerationRef.current;
    const current=()=>request===quadReadGenerationRef.current && ownsQuadInput(own);
    if (!own.context.orderId || !own.context.documentId || !ownsQuadContext(own)) {
      if (quadAliveRef.current) setQuadReviewMessage("注文・選択PDF・認証を確認してから再取得してください。");
      return;
    }
    setQuadReviewLoading(true); setQuadReviewMessage("");
    try {
      if (!current()) return;
      const response = await apiClient.get<QuadReviewPayload>(`/orders/${own.context.orderId}/workflow-v2/quad-review`,
        {params:{document_id:own.context.documentId}});
      if (!current()) return;
      const receipt=response.data?.source_receipt;
      const pdf=receipt?.selected_pdf_receipt as Record<string,unknown> | undefined;
      if (response.data?.order_id!==own.context.orderId || !receipt || !pdf
        || pdf.order_id!==own.context.orderId || pdf.document_id!==own.context.documentId
        || !isPositiveWorkflowRevision(receipt.workflow_revision)) {
        throw new Error("4点確認の選択PDFまたはsource receiptを確認できません。");
      }
      quadSourceRef.current={review:response.data,context:own.context,generation:own.generation,auth:own.auth!};
      setQuadReview(response.data);
      const savedQuad = response.data?.saved_override?.quad_px;
      const savedRotation = response.data?.saved_override?.rotation_degrees === 180 ? 180 : 0;
      if (canAdoptReadEditorInput("quad") && Array.isArray(savedQuad) && savedQuad.length===4) {
        if (sameQuadOverrideSource(response.data.saved_override?.source_receipt,receipt))
          setManualQuadPoints(savedRotation === 180 ? [...savedQuad.slice(2), ...savedQuad.slice(0, 2)] : savedQuad);
        else {
          setManualQuadPoints([]);
          setQuadReviewMessage("保存済み4点のPDF・入力の正本を確認できません。保存済み補正点は反映していません。");
        }
      } else if (canAdoptReadEditorInput("quad")) setManualQuadPoints([]);
    } catch (err: any) {
      if (current()) setQuadReviewMessage(formatApiError(err,"4点確認データの取得に失敗しました"));
    } finally {
      if (request===quadReadGenerationRef.current && quadAliveRef.current) setQuadReviewLoading(false);
    }
  };
    return loadQuadReview(...args as Parameters<typeof loadQuadReview>);
  }) as WorkflowRuntime["loadQuadReview"];

  const invokeSaveQuadAndRerun = ((...args: any[]) => {
    const { orderId, setVisibleStep, busyGenerationRef, quadContextGenerationRef, quadCommandGenerationRef, quadBusyOwnerRef, setBusy, setMessage, setError, effectiveFaxRotation, quadContextRef, quadSourceRef, quadAuth, pageOperationGenerationRef, captureQuadOwner, ownsQuadContext, ownsQuadInput, quadReview, invalidateSheetPreSaveChecks, confirmWorkflowReplacement, beginWorkflowEditorEdit, finishWorkflowEditorEdit, captureWorkflowInputVersion, workflowMutationConfig, workflowFromMutationResponse, adoptOwnWorkflowCommandResponse, retireReplacedWorkflowInput } = runtime;
    const saveQuadAndRerun = async (decision: "approved_estimate" | "manual_override", quadPx: number[][]) => {
    if (!orderId || !Array.isArray(quadPx) || quadPx.length!==4) {
      setQuadReviewMessage("4点が揃っていません。"); return;
    }
    const source=quadSourceRef.current;
    if (!source || source.review!==quadReview || source.generation!==quadContextGenerationRef.current
      || source.context.orderId!==quadContextRef.current.orderId || source.context.documentId!==quadContextRef.current.documentId
      || source.context.route!==quadContextRef.current.route || source.auth!==quadAuth()) {
      setQuadReviewMessage("選択PDFの4点確認source receiptを取得してから保存してください。"); return;
    }
    const receipt=source.review.source_receipt;
    if (!receipt) { setQuadReviewMessage("4点確認source receiptがありません。"); return; }
    if (typeof receipt.geometry_source_digest!=="string" || !receipt.geometry_source_digest) {
      setQuadReviewMessage("4点のgeometry_source_digestが未記録です。補正保存・OCR再実行を停止しています。"); return;
    }
    if (!confirmWorkflowReplacement("quad")) return;
    beginWorkflowEditorEdit("quad", true);
    const captured=captureWorkflowInputVersion("quad"), own=captureQuadOwner();
    const operation=++quadCommandGenerationRef.current;
    ++pageOperationGenerationRef.current;
    captured.operationGeneration=pageOperationGenerationRef.current;
    let busyOwner:number | null=null;
    const current=()=>operation===quadCommandGenerationRef.current && ownsQuadInput(own)
      && captured.operationGeneration===pageOperationGenerationRef.current
      && (busyOwner===null || busyOwner===busyGenerationRef.current);
    const points=quadPx.map(point=>[...point]);
    if (!current()) return;
    setBusy("quad review save"); busyOwner=busyGenerationRef.current; quadBusyOwnerRef.current=busyOwner;
    captured.busyGeneration=busyOwner;
    setError(""); setQuadReviewMessage("");
    try {
      if (captured.revision!==receipt.workflow_revision) throw new Error("4点確認後にworkflow版が変わりました。元の入力は保存していません。");
      if (!current()) return;
      const quadResponse=await apiClient.put(`/orders/${own.context.orderId}/workflow-v2/quad-review`,
        {decision,quad_px:points,source_receipt:receipt,rotation_degrees:effectiveFaxRotation},workflowMutationConfig(captured));
      if (!current()) return;
      if (workflowFromMutationResponse(quadResponse.data)?.revision!==captured.revision!+1)
        throw new Error("4点補正のown revision遷移を確認できません。");
      if (!adoptOwnWorkflowCommandResponse(quadResponse.data,captured))
        throw new Error("4点補正の保存中に注文または入力が変更されました。");
      const ownRevision=workflowFromMutationResponse(quadResponse.data)?.revision;
      if (!isPositiveWorkflowRevision(ownRevision)) throw new Error("4点補正のown revisionを確認できません。");
      const rerunInputVersion={...captured,revision:ownRevision,bootstrap:false};
      if (!current()) return;
      const response=await apiClient.post(`/orders/${own.context.orderId}/workflow-v2/ocr-runs`,
        {stale_action:"retry",force:true,mode:"hakodate",document_id:own.context.documentId,rotation_degrees:effectiveFaxRotation},
        workflowMutationConfig(rerunInputVersion));
      if (!current()) return;
      if (!adoptOwnWorkflowCommandResponse(response.data,rerunInputVersion))
        throw new Error("OCR再実行中に注文または入力が変更されました。");
      finishWorkflowEditorEdit("quad");
      quadSourceRef.current=null;
      retireReplacedWorkflowInput("quad"); invalidateSheetPreSaveChecks();
      setMessage("4点補正を保存し、OCRを再実行中です。完了後に正解OCRを選択してください。");
      setVisibleStep(2);
    } catch (err:any) {
      if (current()) setError(formatApiError(err,"4点補正の保存またはOCR再実行に失敗しました"));
    } finally {
      if (operation===quadCommandGenerationRef.current && busyOwner===busyGenerationRef.current && ownsQuadContext(own)) {
        setBusy(""); quadBusyOwnerRef.current=null;
      }
    }
  };
    return saveQuadAndRerun(...args as Parameters<typeof saveQuadAndRerun>);
  }) as WorkflowRuntime["saveQuadAndRerun"];

  const invokeLoadAxisReview = ((...args: any[]) => {
    const { orderId, quadAliveRef, message, axisReadGenerationRef, captureAxisOwner, ownsAxisInput, axisSourceRef, canAdoptReadEditorInput, getHeaderAxisTimeoutMs } = runtime;
    const loadAxisReview = async (axis:"header"|"row") => {
    const own=captureAxisOwner(axis), request=++axisReadGenerationRef.current[axis];
    const loading=axis==="header"?setHeaderAxisLoading:setRowAxisLoading;
    const message=axis==="header"?setHeaderAxisMessage:setRowAxisMessage;
    const current=()=>request===axisReadGenerationRef.current[axis] && ownsAxisInput(axis,own);
    if (!current() || !own.context.documentId) {
      if (quadAliveRef.current) message("注文・選択PDF・認証を確認してから再取得してください。");
      return;
    }
    loading(true); message(""); delete axisSourceRef.current[axis];
    try {
      if (!current()) return;
      const response=await apiClient.get<HeaderAxisReviewPayload|RowAxisReviewPayload>(`/orders/${own.context.orderId}/workflow-v2/${axis}-axis-review`,
        {params:{document_id:own.context.documentId},timeout:getHeaderAxisTimeoutMs()});
      if (!current()) return;
      const review=response.data, receipt=review?.source_receipt;
      const pdf=receipt?.selected_pdf_receipt as Record<string,unknown>|undefined;
      if (review?.order_id!==own.context.orderId || !receipt || !pdf || pdf.order_id!==own.context.orderId
        || pdf.document_id!==own.context.documentId || !isPositiveWorkflowRevision(receipt.workflow_revision)) {
        throw new Error("選択PDFのsource_receipt契約を確認できません。補正保存・OCR再実行を停止しています。");
      }
      axisSourceRef.current[axis]={review,own};
      if (axis==="header") setHeaderAxisReview(review as HeaderAxisReviewPayload);
      else setRowAxisReview(review as RowAxisReviewPayload);
      if (canAdoptReadEditorInput(axis)) {
        const saved=axis==="header"?(review as HeaderAxisReviewPayload).saved_override?.corrected_xs:(review as RowAxisReviewPayload).saved_override?.corrected_ys;
        const detected=axis==="header"?(review as HeaderAxisReviewPayload).x_positions:(review as RowAxisReviewPayload).y_positions;
        const validSaved=Array.isArray(saved) && saved.length>=2;
        const validSource=!validSaved || sameQuadOverrideSource(review.saved_override?.source_receipt,receipt);
        const next=validSource?(validSaved?saved:detected):[];
        const points=(Array.isArray(next)?next:[]).map(value=>Number(value)).filter(Number.isFinite);
        if (axis==="header") { setHeaderAxisXs(points); setSelectedHeaderAxisIndex(null); setHeaderAxisAddMode(false); }
        else {
          const rowReview = review as RowAxisReviewPayload;
          const boundaries = validSource ? rowReview.saved_override?.body_day_boundary_indexes ?? rowReview.body_day_boundary_indexes : null;
          setRowDayBoundaries(Array.isArray(rowReview.calendar_days) && rowReview.calendar_days.length > 0
            ? Array.from({length: rowReview.calendar_days.length + 1}, (_, index) => boundaries?.[index]?.toString() ?? "")
            : []);
          setRowAxisYs(points); setSelectedRowAxisIndex(null); setRowAxisAddMode(false);
        }
        if (!validSource) message("保存済み補正のPDF・入力の正本を確認できません。補正点は反映していません。");
      }
    } catch(err:any) { if (current()) message(formatApiError(err,"交点確認データの取得に失敗しました")); }
    finally { if (request===axisReadGenerationRef.current[axis] && quadAliveRef.current) loading(false); }
  };
    return loadAxisReview(...args as Parameters<typeof loadAxisReview>);
  }) as WorkflowRuntime["loadAxisReview"];

  const invokeSaveAxisAndRerun = ((...args: any[]) => {
    const { orderId, setVisibleStep, busyGenerationRef, quadAliveRef, setBusy, message, setMessage, setError, setSheetAutoEditResult, setLocalAnomalyReview, setSelectedAutoEditIndex, setSelectedAnomalyIndex, effectiveFaxRotation, pageOperationGenerationRef, ownsPageContext, axisReadGenerationRef, captureAxisOwner, ownsAxisInput, axisSourceRef, headerAxisReview, rowAxisReview, confirmWorkflowReplacement, beginWorkflowEditorEdit, finishWorkflowEditorEdit, captureWorkflowInputVersion, workflowMutationConfig, workflowFromMutationResponse, adoptOwnWorkflowCommandResponse, retireReplacedWorkflowInput, getHeaderAxisTimeoutMs, getHeaderAxisExpectedCount } = runtime;
    const saveAxisAndRerun = async (axis:"header"|"row") => {
    const message=axis==="header"?setHeaderAxisMessage:setRowAxisMessage;
    const review=axis==="header"?headerAxisReview:rowAxisReview;
    const points=[...(axis==="header"?headerAxisXs:rowAxisYs)];
    const source=axisSourceRef.current[axis], receipt=source?.review.source_receipt;
    if (!source || source.review!==review || !receipt || !ownsPageContext(source.own)) {
      message("選択PDFのsource_receiptを取得してから保存してください。"); return;
    }
    if (typeof receipt.geometry_source_digest!=="string" || !receipt.geometry_source_digest) {
      message("交点のgeometry_source_digestが未記録です。補正保存・OCR再実行を停止しています。"); return;
    }
    const coordinateSpace=review?.coordinate_space;
    if (points.length<2 || !coordinateSpace?.width || !coordinateSpace.height) { message("交点または座標系が不足しています。"); return; }
    if (axis === "row" && (!rowAxisReview?.calendar_days?.length
        || rowDayBoundaries.length !== rowAxisReview.calendar_days.length + 1
        || rowDayBoundaries.some(value => !/^\d+$/.test(value)))) {
      message("対象期間の日境界と最終境界を整数で指定してください。"); return;
    }
    if (axis==="header") {
      const expectedCount=getHeaderAxisExpectedCount();
      if (expectedCount>0 && points.length!==expectedCount) {
        message(`原本の縦罫線を確認してください。必要な境界 ${expectedCount} 本 / 現在 ${points.length} 本です。`); return;
      }
    }
    if (!confirmWorkflowReplacement(axis)) return;
    beginWorkflowEditorEdit(axis,true);
    const operation=++pageOperationGenerationRef.current;
    ++axisReadGenerationRef.current[axis];
    if (axis==="header") setHeaderAxisLoading(false); else setRowAxisLoading(false);
    setBusy(`${axis} axis save`);
    const busyOwner=busyGenerationRef.current, captured=captureWorkflowInputVersion(axis), own=captureAxisOwner(axis);
    const current=()=>operation===pageOperationGenerationRef.current && busyOwner===busyGenerationRef.current && ownsAxisInput(axis,own);
    setError(""); message("");
    try {
      if (!current()) return;
      if (captured.revision!==receipt.workflow_revision) throw new Error("交点確認後にworkflow版が変わりました。元の入力は保存していません。");
      const response=await apiClient.put(`/orders/${own.context.orderId}/workflow-v2/${axis}-axis-review`,
        {...(axis==="header"?{corrected_xs:points}:{corrected_ys:points,
          body_day_boundary_indexes:rowDayBoundaries.map(Number), day_labels:rowAxisReview?.calendar_days?.map(day => day.date)}),coordinate_space:coordinateSpace,source_receipt:receipt},
        workflowMutationConfig(captured,{timeout:getHeaderAxisTimeoutMs()}));
      if (!current()) return;
      if (!adoptOwnWorkflowCommandResponse(response.data,captured)) throw new Error("補正保存中に入力が変更されました。");
      const ownRevision=workflowFromMutationResponse(response.data)?.revision;
      if (!isPositiveWorkflowRevision(ownRevision)) throw new Error("補正保存のown revisionを確認できません。");
      const rerunInputVersion={...captured,revision:ownRevision,bootstrap:false};
      if (!current()) return;
      const rerun=await apiClient.post(`/orders/${own.context.orderId}/workflow-v2/ocr-runs`,
        {stale_action:"retry",force:true,mode:"hakodate",document_id:own.context.documentId,rotation_degrees:effectiveFaxRotation},workflowMutationConfig(rerunInputVersion,{timeout:getHeaderAxisTimeoutMs()}));
      if (!current()) return;
      if (!adoptOwnWorkflowCommandResponse(rerun.data,rerunInputVersion)) throw new Error("OCR再実行中に入力が変更されました。");
      finishWorkflowEditorEdit(axis); delete axisSourceRef.current[axis];
      retireReplacedWorkflowInput(axis);
      setSheetAutoEditResult(null); setLocalAnomalyReview(null); setSelectedAnomalyIndex(null); setSelectedAutoEditIndex(null);
      setMessage(axis==="header"?"ヘッダー交点補正を保存し、OCRを再実行しました。":"行境界補正を保存し、OCRを再実行しました。"); setVisibleStep(2);
    } catch(err:any) { if (current()) setError(formatApiError(err,"交点補正の保存またはOCR再実行に失敗しました")); }
    finally { if (operation===pageOperationGenerationRef.current && busyOwner===busyGenerationRef.current && quadAliveRef.current) setBusy(""); }
  };
    return saveAxisAndRerun(...args as Parameters<typeof saveAxisAndRerun>);
  }) as WorkflowRuntime["saveAxisAndRerun"];

  const invokeLoadHeaderAxisReview = ((...args: any[]) => {
    const { loadAxisReview } = runtime;
    const loadHeaderAxisReview = async () => { await loadAxisReview("header"); };
    return loadHeaderAxisReview(...args as Parameters<typeof loadHeaderAxisReview>);
  }) as WorkflowRuntime["loadHeaderAxisReview"];

  const invokeSaveHeaderAxisAndRerun = ((...args: any[]) => {
    const { saveAxisAndRerun } = runtime;
    const saveHeaderAxisAndRerun = async () => { await saveAxisAndRerun("header"); };
    return saveHeaderAxisAndRerun(...args as Parameters<typeof saveHeaderAxisAndRerun>);
  }) as WorkflowRuntime["saveHeaderAxisAndRerun"];

  const invokeLoadRowAxisReview = ((...args: any[]) => {
    const { loadAxisReview } = runtime;
    const loadRowAxisReview = async () => { await loadAxisReview("row"); };
    return loadRowAxisReview(...args as Parameters<typeof loadRowAxisReview>);
  }) as WorkflowRuntime["loadRowAxisReview"];

  const invokeSaveRowAxisAndRerun = ((...args: any[]) => {
    const { saveAxisAndRerun } = runtime;
    const saveRowAxisAndRerun = async () => { await saveAxisAndRerun("row"); };
    return saveRowAxisAndRerun(...args as Parameters<typeof saveRowAxisAndRerun>);
  }) as WorkflowRuntime["saveRowAxisAndRerun"];

  const invokeHandleQuadImageClick = ((...args: any[]) => {
    const { beginWorkflowEditorEdit } = runtime;
    const handleQuadImageClick = (event: MouseEvent<HTMLImageElement>) => {
    if (!manualQuadMode || manualQuadPoints.length >= 4) return;
    const image = event.currentTarget;
    const rect = image.getBoundingClientRect();
    const naturalWidth = image.naturalWidth || rect.width;
    const naturalHeight = image.naturalHeight || rect.height;
    const x = ((event.clientX - rect.left) / rect.width) * naturalWidth;
    const y = ((event.clientY - rect.top) / rect.height) * naturalHeight;
    beginWorkflowEditorEdit("quad");
    setManualQuadPoints((current) => [...current, [Number(x.toFixed(2)), Number(y.toFixed(2))]].slice(0, 4));
  };
    return handleQuadImageClick(...args as Parameters<typeof handleQuadImageClick>);
  }) as WorkflowRuntime["handleQuadImageClick"];

  const invokeHeaderAxisPointerToCanvasX = ((...args: any[]) => {
    const { headerAxisReview } = runtime;
    const headerAxisPointerToCanvasX = (event: MouseEvent<SVGSVGElement>) => {
    const svg = event.currentTarget;
    const rect = svg.getBoundingClientRect();
    const cropX0 = Number(headerAxisReview?.crop_box?.[0] || 0);
    const width = Number(headerAxisReview?.image_size?.[0] || rect.width || 1);
    const xInCrop = ((event.clientX - rect.left) / Math.max(rect.width, 1)) * width;
    return Number((cropX0 + xInCrop).toFixed(3));
  };
    return headerAxisPointerToCanvasX(...args as Parameters<typeof headerAxisPointerToCanvasX>);
  }) as WorkflowRuntime["headerAxisPointerToCanvasX"];

  const invokeMoveHeaderAxis = ((...args: any[]) => {
    const { headerAxisReview, beginWorkflowEditorEdit } = runtime;
    const moveHeaderAxis = (index: number, nextX: number) => {
    const canvasWidth = Number(headerAxisReview?.canvas_size?.[0] || headerAxisReview?.coordinate_space?.width || 0);
    beginWorkflowEditorEdit("header");
    setHeaderAxisXs((current) => {
      if (index < 0 || index >= current.length) return current;
      const minX = index > 0 ? current[index - 1] + 1 : 0;
      const maxX = index < current.length - 1 ? current[index + 1] - 1 : canvasWidth || Number.MAX_SAFE_INTEGER;
      const clamped = Math.min(Math.max(nextX, minX), maxX);
      return current.map((value, idx) => (idx === index ? Number(clamped.toFixed(3)) : value));
    });
  };
    return moveHeaderAxis(...args as Parameters<typeof moveHeaderAxis>);
  }) as WorkflowRuntime["moveHeaderAxis"];

  const invokeNormalizeHeaderAxisXs = ((...args: any[]) => {
    const { headerAxisReview } = runtime;
    const normalizeHeaderAxisXs = (values: number[]) => {
    const canvasWidth = Number(headerAxisReview?.canvas_size?.[0] || headerAxisReview?.coordinate_space?.width || 0);
    const maxX = canvasWidth || Number.MAX_SAFE_INTEGER;
    const sorted = values
      .map((value) => Number(value))
      .filter(Number.isFinite)
      .map((value) => Math.min(Math.max(value, 0), maxX))
      .sort((a, b) => a - b);
    const normalized: number[] = [];
    for (const value of sorted) {
      if (normalized.length && Math.abs(value - normalized[normalized.length - 1]) < 1) continue;
      normalized.push(Number(value.toFixed(3)));
    }
    return normalized;
  };
    return normalizeHeaderAxisXs(...args as Parameters<typeof normalizeHeaderAxisXs>);
  }) as WorkflowRuntime["normalizeHeaderAxisXs"];

  const invokeAddHeaderAxisAt = ((...args: any[]) => {
    const { beginWorkflowEditorEdit, normalizeHeaderAxisXs } = runtime;
    const addHeaderAxisAt = (nextX: number) => {
    beginWorkflowEditorEdit("header");
    setHeaderAxisXs((current) => {
      const next = normalizeHeaderAxisXs([...current, nextX]);
      const insertedIndex = next.findIndex((value) => Math.abs(value - Number(nextX)) < 1);
      setSelectedHeaderAxisIndex(insertedIndex >= 0 ? insertedIndex : null);
      return next;
    });
  };
    return addHeaderAxisAt(...args as Parameters<typeof addHeaderAxisAt>);
  }) as WorkflowRuntime["addHeaderAxisAt"];

  const invokeDeleteSelectedHeaderAxis = ((...args: any[]) => {
    const { beginWorkflowEditorEdit } = runtime;
    const deleteSelectedHeaderAxis = () => {
    if (selectedHeaderAxisIndex === null) {
      setHeaderAxisMessage("削除するヘッダー縦軸を選択してください。");
      return;
    }
    beginWorkflowEditorEdit("header");
    setHeaderAxisXs((current) => current.filter((_, idx) => idx !== selectedHeaderAxisIndex));
    setSelectedHeaderAxisIndex(null);
    setHeaderAxisMessage("");
  };
    return deleteSelectedHeaderAxis(...args as Parameters<typeof deleteSelectedHeaderAxis>);
  }) as WorkflowRuntime["deleteSelectedHeaderAxis"];

  const invokeResetHeaderAxisXs = ((...args: any[]) => {
    const { headerAxisReview, beginWorkflowEditorEdit, normalizeHeaderAxisXs } = runtime;
    const resetHeaderAxisXs = () => {
    const detectedXs = (Array.isArray(headerAxisReview?.x_positions) ? headerAxisReview?.x_positions : [])
      .map((value) => Number(value))
      .filter(Number.isFinite);
    beginWorkflowEditorEdit("header");
    setHeaderAxisXs(normalizeHeaderAxisXs(detectedXs));
    setSelectedHeaderAxisIndex(null);
    setHeaderAxisAddMode(false);
    setHeaderAxisMessage("");
  };
    return resetHeaderAxisXs(...args as Parameters<typeof resetHeaderAxisXs>);
  }) as WorkflowRuntime["resetHeaderAxisXs"];

  const invokeHandleHeaderAxisPointerMove = ((...args: any[]) => {
    const { headerAxisPointerToCanvasX, moveHeaderAxis } = runtime;
    const handleHeaderAxisPointerMove = (event: MouseEvent<SVGSVGElement>) => {
    if (draggingHeaderAxisIndex === null) return;
    moveHeaderAxis(draggingHeaderAxisIndex, headerAxisPointerToCanvasX(event));
  };
    return handleHeaderAxisPointerMove(...args as Parameters<typeof handleHeaderAxisPointerMove>);
  }) as WorkflowRuntime["handleHeaderAxisPointerMove"];

  const invokeHandleHeaderAxisCanvasClick = ((...args: any[]) => {
    const { headerAxisPointerToCanvasX, addHeaderAxisAt } = runtime;
    const handleHeaderAxisCanvasClick = (event: MouseEvent<SVGSVGElement>) => {
    if (!headerAxisAddMode) return;
    addHeaderAxisAt(headerAxisPointerToCanvasX(event));
    setHeaderAxisAddMode(false);
  };
    return handleHeaderAxisCanvasClick(...args as Parameters<typeof handleHeaderAxisCanvasClick>);
  }) as WorkflowRuntime["handleHeaderAxisCanvasClick"];

  const invokeRowAxisPointerToCanvasY = ((...args: any[]) => {
    const { rowAxisReview } = runtime;
    const rowAxisPointerToCanvasY = (event: MouseEvent<SVGSVGElement>) => {
    const svg = event.currentTarget;
    const rect = svg.getBoundingClientRect();
    const height = Number(rowAxisReview?.image_size?.[1] || rect.height || 1);
    return Number((((event.clientY - rect.top) / Math.max(rect.height, 1)) * height).toFixed(3));
  };
    return rowAxisPointerToCanvasY(...args as Parameters<typeof rowAxisPointerToCanvasY>);
  }) as WorkflowRuntime["rowAxisPointerToCanvasY"];

  const invokeNormalizeRowAxisYs = ((...args: any[]) => {
    const { rowAxisReview } = runtime;
    const normalizeRowAxisYs = (values: number[]) => {
    const canvasHeight = Number(rowAxisReview?.canvas_size?.[1] || rowAxisReview?.coordinate_space?.height || 0);
    const maxY = canvasHeight || Number.MAX_SAFE_INTEGER;
    const sorted = values
      .map((value) => Number(value))
      .filter(Number.isFinite)
      .map((value) => Math.min(Math.max(value, 0), maxY))
      .sort((a, b) => a - b);
    const normalized: number[] = [];
    for (const value of sorted) {
      if (normalized.length && value === normalized[normalized.length - 1]) continue;
      normalized.push(value);
    }
    return normalized;
  };
    return normalizeRowAxisYs(...args as Parameters<typeof normalizeRowAxisYs>);
  }) as WorkflowRuntime["normalizeRowAxisYs"];

  const invokeMoveRowAxis = ((...args: any[]) => {
    const { rowAxisReview, beginWorkflowEditorEdit } = runtime;
    const moveRowAxis = (index: number, nextY: number) => {
    const canvasHeight = Number(rowAxisReview?.canvas_size?.[1] || rowAxisReview?.coordinate_space?.height || 0);
    beginWorkflowEditorEdit("row");
    setRowAxisYs((current) => {
      if (index < 0 || index >= current.length) return current;
      const minY = index > 0 ? current[index - 1] + 1 : 0;
      const maxY = index < current.length - 1 ? current[index + 1] - 1 : canvasHeight || Number.MAX_SAFE_INTEGER;
      const clamped = Math.min(Math.max(nextY, minY), maxY);
      return current.map((value, idx) => (idx === index ? Number(clamped.toFixed(3)) : value));
    });
  };
    return moveRowAxis(...args as Parameters<typeof moveRowAxis>);
  }) as WorkflowRuntime["moveRowAxis"];

  const invokeAddRowAxisAt = ((...args: any[]) => {
    const { beginWorkflowEditorEdit, normalizeRowAxisYs } = runtime;
    const addRowAxisAt = (nextY: number) => {
    beginWorkflowEditorEdit("row");
    setRowAxisYs((current) => {
      const next = normalizeRowAxisYs([...current, nextY]);
      const insertedIndex = next.findIndex((value) => Math.abs(value - Number(nextY)) < 1);
      setSelectedRowAxisIndex(insertedIndex >= 0 ? insertedIndex : null);
      return next;
    });
    setRowDayBoundaries(current => current.map(() => ""));
    setRowAxisMessage("横線を追加しました。各日の最初の行と最終日の下端を再確認してください。");
  };
    return addRowAxisAt(...args as Parameters<typeof addRowAxisAt>);
  }) as WorkflowRuntime["addRowAxisAt"];

  const invokeDeleteSelectedRowAxis = ((...args: any[]) => {
    const { beginWorkflowEditorEdit } = runtime;
    const deleteSelectedRowAxis = () => {
    if (selectedRowAxisIndex === null) {
      setRowAxisMessage("削除する行境界を選択してください。");
      return;
    }
    beginWorkflowEditorEdit("row");
    setRowAxisYs((current) => current.filter((_, idx) => idx !== selectedRowAxisIndex));
    setRowDayBoundaries(current => current.map(() => ""));
    setSelectedRowAxisIndex(null);
    setRowAxisMessage("横線を削除しました。各日の最初の行と最終日の下端を再確認してください。");
  };
    return deleteSelectedRowAxis(...args as Parameters<typeof deleteSelectedRowAxis>);
  }) as WorkflowRuntime["deleteSelectedRowAxis"];

  const invokeResetRowAxisYs = ((...args: any[]) => {
    const { rowAxisReview, beginWorkflowEditorEdit, normalizeRowAxisYs } = runtime;
    const resetRowAxisYs = () => {
    const detectedYs = (Array.isArray(rowAxisReview?.y_positions) ? rowAxisReview?.y_positions : [])
      .map((value) => Number(value))
      .filter(Number.isFinite);
    beginWorkflowEditorEdit("row");
    setRowAxisYs(normalizeRowAxisYs(detectedYs));
    setRowDayBoundaries(Array.from({length: (rowAxisReview?.calendar_days?.length ?? 0) + 1}, (_, index) => rowAxisReview?.body_day_boundary_indexes?.[index]?.toString() ?? ""));
    setSelectedRowAxisIndex(null);
    setRowAxisAddMode(false);
    setRowAxisMessage("");
  };
    return resetRowAxisYs(...args as Parameters<typeof resetRowAxisYs>);
  }) as WorkflowRuntime["resetRowAxisYs"];

  const invokeHandleRowAxisPointerMove = ((...args: any[]) => {
    const { rowAxisPointerToCanvasY, moveRowAxis } = runtime;
    const handleRowAxisPointerMove = (event: MouseEvent<SVGSVGElement>) => {
    if (draggingRowAxisIndex === null) return;
    moveRowAxis(draggingRowAxisIndex, rowAxisPointerToCanvasY(event));
  };
    return handleRowAxisPointerMove(...args as Parameters<typeof handleRowAxisPointerMove>);
  }) as WorkflowRuntime["handleRowAxisPointerMove"];

  const invokeHandleRowAxisCanvasClick = ((...args: any[]) => {
    const { rowAxisPointerToCanvasY, addRowAxisAt } = runtime;
    const handleRowAxisCanvasClick = (event: MouseEvent<SVGSVGElement>) => {
    if (!rowAxisAddMode) return;
    addRowAxisAt(rowAxisPointerToCanvasY(event));
    setRowAxisAddMode(false);
  };
    return handleRowAxisCanvasClick(...args as Parameters<typeof handleRowAxisCanvasClick>);
  }) as WorkflowRuntime["handleRowAxisCanvasClick"];

  return { storedQuadReview, setQuadReview, quadReviewLoading, setQuadReviewLoading, quadReviewMessage, setQuadReviewMessage, manualQuadMode, setManualQuadMode, manualQuadPoints, setManualQuadPoints, faxRotation, setFaxRotation, storedHeaderAxisReview, setHeaderAxisReview, headerAxisLoading, setHeaderAxisLoading, headerAxisMessage, setHeaderAxisMessage, headerAxisXs, setHeaderAxisXs, draggingHeaderAxisIndex, setDraggingHeaderAxisIndex, headerAxisTimeoutSeconds, setHeaderAxisTimeoutSeconds, selectedHeaderAxisIndex, setSelectedHeaderAxisIndex, headerAxisAddMode, setHeaderAxisAddMode, storedRowAxisReview, setRowAxisReview, rowAxisLoading, setRowAxisLoading, rowAxisMessage, setRowAxisMessage, rowAxisYs, setRowAxisYs, rowDayBoundaries, setRowDayBoundaries, draggingRowAxisIndex, setDraggingRowAxisIndex, selectedRowAxisIndex, setSelectedRowAxisIndex, rowAxisAddMode, setRowAxisAddMode, captureAxisOwner: invokeCaptureAxisOwner, ownsAxisInput: invokeOwnsAxisInput, captureQuadOwner: invokeCaptureQuadOwner, ownsQuadContext: invokeOwnsQuadContext, ownsQuadInput: invokeOwnsQuadInput, getHeaderAxisTimeoutMs: invokeGetHeaderAxisTimeoutMs, getHeaderAxisExpectedCount: invokeGetHeaderAxisExpectedCount, loadQuadReview: invokeLoadQuadReview, saveQuadAndRerun: invokeSaveQuadAndRerun, loadAxisReview: invokeLoadAxisReview, saveAxisAndRerun: invokeSaveAxisAndRerun, loadHeaderAxisReview: invokeLoadHeaderAxisReview, saveHeaderAxisAndRerun: invokeSaveHeaderAxisAndRerun, loadRowAxisReview: invokeLoadRowAxisReview, saveRowAxisAndRerun: invokeSaveRowAxisAndRerun, handleQuadImageClick: invokeHandleQuadImageClick, headerAxisPointerToCanvasX: invokeHeaderAxisPointerToCanvasX, moveHeaderAxis: invokeMoveHeaderAxis, normalizeHeaderAxisXs: invokeNormalizeHeaderAxisXs, addHeaderAxisAt: invokeAddHeaderAxisAt, deleteSelectedHeaderAxis: invokeDeleteSelectedHeaderAxis, resetHeaderAxisXs: invokeResetHeaderAxisXs, handleHeaderAxisPointerMove: invokeHandleHeaderAxisPointerMove, handleHeaderAxisCanvasClick: invokeHandleHeaderAxisCanvasClick, rowAxisPointerToCanvasY: invokeRowAxisPointerToCanvasY, normalizeRowAxisYs: invokeNormalizeRowAxisYs, moveRowAxis: invokeMoveRowAxis, addRowAxisAt: invokeAddRowAxisAt, deleteSelectedRowAxis: invokeDeleteSelectedRowAxis, resetRowAxisYs: invokeResetRowAxisYs, handleRowAxisPointerMove: invokeHandleRowAxisPointerMove, handleRowAxisCanvasClick: invokeHandleRowAxisCanvasClick };
}
