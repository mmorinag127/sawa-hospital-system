import { type KeyboardEvent, type MouseEvent, useEffect, useMemo, useRef, useState } from "react";
import type { WorkflowV2, OrderVersion, OrderDetail, PreSaveChecks, PreSaveStatus, QuadReviewPayload, HeaderAxisReviewPayload, RecognitionReviewPayload, RowAxisReviewPayload, FacilitySuggestionCandidate, ContextSuggestion, OcrResult, InspectionPayload, SheetPayload, OcrNumericCellItem, SheetAutoEditPatch, SheetAutoEditResult, SheetAnomalyWarning, TargetCellMapItem, OverlayBox, ConfidenceDisplayMode, Step3LayoutMode, OcrPreviewMode, OcrRunMode, OutputPreviewType, OutputPreview, LlmPromptPreset, FacilityOption, FacilityTemplateStatus, ExpandedCellCopyMode, FacilityTemplateColumn, WeekOption, WorkflowRevisionToken } from "../../../features/orders/workflowTypes";
import { resolveCanonicalFacility, canonicalFacilityResolutionMessage, isPositiveWorkflowRevision, sameRecordedValue, sameQuadOverrideSource, workflowRevisionTokenFromRead } from "../../../features/orders/workflowContracts";
import { nativeOcrOwner, type NativeOcrOwner } from "../../../features/orders/nativeOcrOwner";
import { apiClient, hasActiveSessionAuthHeader } from "../../../services/apiClient";
import { emptyContext, defaultSheet, DEFAULT_HEADER_AXIS_REQUEST_TIMEOUT_MS, WORKFLOW_READ_PENDING_MESSAGE, CANONICAL_SOURCE_READ_TIMEOUT_MS, MAX_HEADER_AXIS_REQUEST_TIMEOUT_MS, MIN_HEADER_AXIS_REQUEST_TIMEOUT_MS, baseStepLabels, HAKODATE_REVIEW_CANVAS, AI_REVIEW_REQUEST_TIMEOUT_MS, recognitionReviewReason } from "../constants";
import { formatJson, weekValueFromRange, weekRangeFromValue, describeWorkflowBlocker, stateLabel, formatFacilityLabel, contextSuggestionWeekValue, stepIndexForState, normalizeExpandedCellCopyMode, formatApiError } from "../helpers/formatting";
import { isLockedSheetField, classificationVisible, normalizeSheetPayload } from "../helpers/sheet";
import { editableQuantities, isNumericQuantity, isQuantityField, pendingQuantities, quantityReview } from "../../../features/orders/sheetQuantities";
import {
  deriveWeekValueFromCalendarRange,
  formatWeekLabel,
  isConcreteWeekValue,
  normalizeConcreteWeekValue,
  normalizeWeekValue,
} from "../../../features/orders/orderDetailUtils";
import { browserSessionKey, subscribeBrowserSession } from "../../../services/browserSession";
import type { WorkflowRuntime, ActionAdoption } from "../runtime";

export function useOrderWorkflow(runtime: WorkflowRuntime) {
const { orderId } = runtime;

  const [workflow, setWorkflow] = useState<WorkflowV2 | null>(null);
  const [ocrResetPrompt, setOcrResetPrompt] = useState<{orderId:string;revision:WorkflowRevisionToken;auth:string|null}|null>(null);
  const workflowJobRef = useRef<{orderId:string;workflowOrderId?:string;jobOrderId?:string|null;jobId:string|null;attemptId:string|null;state?:string;native_ingest?:unknown}>({orderId,jobId:null,attemptId:null});
  workflowJobRef.current={orderId,workflowOrderId:workflow?.order_id,jobOrderId:workflow?.ocr_job?.order_id ?? null,
    jobId:workflow?.ocr_job?.ocr_job_id ?? null,attemptId:workflow?.ocr_job?.workflow_attempt_id ?? null,state:workflow?.state,
    ...(workflow?.ocr_job && "native_ingest" in workflow.ocr_job ? {native_ingest:workflow.ocr_job.native_ingest} : {})};
  const [ocrResults, setOcrResults] = useState<OcrResult[]>([]);
  const ocrCompletionRefreshRef = useRef<string | null>(null);
  const [visibleStep, setVisibleStep] = useState(1);
  const [visibleStepReady, setVisibleStepReady] = useState(false);
  const [displayEpoch, setDisplayEpoch] = useState(0);
  const [displayLoading, setDisplayLoading] = useState(false);
  const displayRequestRef = useRef(0);
  const displayReadyRef = useRef("");
  const initialDisplayReadRef = useRef<{scope: string; revision: number; order: string; document: string; route: string; auth: string | null; inputGeneration: number} | null>(null);
  const summaryDocumentRef = useRef<{order: string; route: string; document: string} | null>(null);
  const [storedPdfUrl, setPdfUrl] = useState<string>("");
  const [pdfError, setPdfError] = useState<string>("");
  const refreshGenerationRef = useRef(0);
  const [ocrRunMode, setOcrRunMode] = useState<OcrRunMode>("hakodate");
  const [llmProvider, setLlmProvider] = useState<string>("openai");
  const [llmPromptPreset, setLlmPromptPreset] = useState<LlmPromptPreset>("numeric_verification");
  const [llmModelMode, setLlmModelMode] = useState<"flash" | "pro" | "other">("flash");
  const [llmCustomModel, setLlmCustomModel] = useState<string>("");
  const [ocrPrompt, setOcrPrompt] = useState<string>("");

  const invokeCaptureActionInput = ((...args: any[]) => {
    const { pendingSheetCellEditsRef, sheetEditGenerationRef, workflowRevisionRef, selectedOcrResultRef, capturePageOwner, outputEditorSignature } = runtime;
    const captureActionInput = () => ({
    page: capturePageOwner(),
    sheetGeneration: sheetEditGenerationRef.current,
    selectedOcrResult: selectedOcrResultRef.current,
    revision: workflowRevisionRef.current,
    editors: outputEditorSignature(),
    pendingEdits: Array.from(pendingSheetCellEditsRef.current.values()),
  });
    return captureActionInput(...args as Parameters<typeof captureActionInput>);
  }) as WorkflowRuntime["captureActionInput"];

  const invokeOwnsActionInput = ((...args: any[]) => {
    const { pendingSheetCellEditsRef, sheetEditGenerationRef, workflowRevisionRef, selectedOcrResultRef, ownsPageInput, outputEditorSignature, captureActionInput } = runtime;
    const ownsActionInput = (input: ReturnType<typeof captureActionInput>) => ownsPageInput(input.page)
    && input.sheetGeneration === sheetEditGenerationRef.current
    && input.selectedOcrResult === selectedOcrResultRef.current
    && sameRecordedValue(input.revision, workflowRevisionRef.current)
    && sameRecordedValue(input.editors, outputEditorSignature())
    && sameRecordedValue(input.pendingEdits, Array.from(pendingSheetCellEditsRef.current.values()));
    return ownsActionInput(...args as Parameters<typeof ownsActionInput>);
  }) as WorkflowRuntime["ownsActionInput"];

  const invokeAdoptReadWorkflow = ((...args: any[]) => {
    const { orderId, setError, workflowRevisionRef, selectedOcrResultRef, retireOutput } = runtime;
    const adoptReadWorkflow = (next: WorkflowV2 | null | undefined) => {
    if (!next) return;
    selectedOcrResultRef.current = next.selected_ocr_result_id;
    workflowJobRef.current={orderId:next.order_id,workflowOrderId:next.order_id,jobOrderId:next.ocr_job?.order_id ?? null,
      jobId:next.ocr_job?.ocr_job_id ?? null,attemptId:next.ocr_job?.workflow_attempt_id ?? null,state:next.state,
      ...(next.ocr_job && "native_ingest" in next.ocr_job ? {native_ingest:next.ocr_job.native_ingest} : {})};
    setWorkflow(next);
    const token = workflowRevisionTokenFromRead(next);
    if (!sameRecordedValue(token,workflowRevisionRef.current)) {
      retireOutput("download"); retireOutput("preview");
    }
    if (token) {
      workflowRevisionRef.current = token;
      return;
    }
    workflowRevisionRef.current = null;
    setError("workflow revision が不正です。再読込してから操作してください。");
  };
    return adoptReadWorkflow(...args as Parameters<typeof adoptReadWorkflow>);
  }) as WorkflowRuntime["adoptReadWorkflow"];

  const invokeJumpToQuantityReview = ((...args: any[]) => {
    const { orderId, quantityJumpRef, effectiveSelectedDocumentId } = runtime;
    const jumpToQuantityReview = () => {
    quantityJumpRef.current = {orderId, documentId: effectiveSelectedDocumentId};
    setVisibleStep(3);
  };
    return jumpToQuantityReview(...args as Parameters<typeof jumpToQuantityReview>);
  }) as WorkflowRuntime["jumpToQuantityReview"];

  const invokeResolveTargetOverlayBox = ((...args: any[]) => {
    const { overlayImageSize, overlayCoordinateMax, overlayCoordinateTransform } = runtime;
    const resolveTargetOverlayBox = (item: TargetCellMapItem | null | undefined): OverlayBox | null => {
    const bbox = item?.bbox;
    if (!bbox || bbox.length !== 4 || !overlayImageSize.width || !overlayImageSize.height) return null;
    const center = Array.isArray(item?.center) && item.center.length >= 2 ? item.center : null;
    const values = [...bbox, ...(center || [])];
    const normalized = values.every((value) => value >= -0.02 && value <= 1.2);
    if (!normalized && overlayCoordinateTransform) {
      const mapX = (value: number) => (
        (overlayCoordinateTransform.offsetX + value * overlayCoordinateTransform.rawToReviewScale)
        * overlayCoordinateTransform.renderScaleX
      );
      const mapY = (value: number) => (
        (overlayCoordinateTransform.offsetY + value * overlayCoordinateTransform.rawToReviewScale)
        * overlayCoordinateTransform.renderScaleY
      );
      const left = mapX(bbox[0]);
      const top = mapY(bbox[1]);
      const right = mapX(bbox[2]);
      const bottom = mapY(bbox[3]);
      const width = Math.max(right - left, 1);
      const height = Math.max(bottom - top, 1);
      if (!Number.isFinite(left) || !Number.isFinite(top) || !Number.isFinite(width) || !Number.isFinite(height)) {
        return null;
      }
      return {
        left,
        top,
        width,
        height,
        centerLeft: center ? mapX(center[0]) : left + width / 2,
        centerTop: center ? mapY(center[1]) : top + height / 2,
      };
    }
    const coordinateWidth = overlayCoordinateMax.x || overlayImageSize.naturalWidth || 1;
    const coordinateHeight = overlayCoordinateMax.y || overlayImageSize.naturalHeight || 1;
    const scaleX = normalized ? overlayImageSize.width : overlayImageSize.width / coordinateWidth;
    const scaleY = normalized ? overlayImageSize.height : overlayImageSize.height / coordinateHeight;
    const left = bbox[0] * scaleX;
    const top = bbox[1] * scaleY;
    const right = bbox[2] * scaleX;
    const bottom = bbox[3] * scaleY;
    const width = Math.max(right - left, 1);
    const height = Math.max(bottom - top, 1);
    if (!Number.isFinite(left) || !Number.isFinite(top) || !Number.isFinite(width) || !Number.isFinite(height)) {
      return null;
    }
    return {
      left,
      top,
      width,
      height,
      centerLeft: center ? center[0] * scaleX : left + width / 2,
      centerTop: center ? center[1] * scaleY : top + height / 2,
    };
  };
    return resolveTargetOverlayBox(...args as Parameters<typeof resolveTargetOverlayBox>);
  }) as WorkflowRuntime["resolveTargetOverlayBox"];

  const invokeRefreshAll = ((...args: any[]) => {
    const { orderId, selectedDocumentId, activeOrderIdRef, orderDetail, setOrderDetail, setFaxHistoryLoading, faxHistoryRequestRef, faxHistoryAbortRef, setOcrHistoryBeforeId, setOcrHistoryLoading, ocrHistoryRequestRef, ocrHistoryAbortRef, setInspection, setRawInspection, ocrDetailRequestRef, ocrDetailAbortRef, rawInspectionRequestRef, rawInspectionAbortRef, rawInspectionOpenRef, setContextForm, setWeekDraft, setExpandedCellCopyMode, setSheetJsonStale, sheetPayloadRef, setSheetPayload, pendingSheetCellEditsRef, sheetDirtyRef, sheetEditGenerationRef, workflowRevisionRef, capturePageOwner, ownsPageInput, adoptReadWorkflow, canAdoptReadEditorInput, discardSheetDraft, applyPreSaveState, loadRawInspection } = runtime;
    const refreshAll = async (
    callerCurrent: () => boolean = () => true,
    expectedJob: {jobId:string;attemptId:string} | NativeOcrOwner | null = null,
    adopt: ActionAdoption = (publish) => publish(),
    displayScope: "initial" | "summary" | "ocr" | "sheet" | "output" = "summary",
    signal?: AbortSignal,
  ) => {
    if (!orderId) return;
    const own=capturePageOwner();
    if (!ownsPageInput(own) || !callerCurrent()) return;
    const requestedOrderId = orderId;
    if (displayScope === "initial") initialDisplayReadRef.current = null;
    const refreshGeneration = refreshGenerationRef.current + 1;
    refreshGenerationRef.current = refreshGeneration;
    faxHistoryRequestRef.current += 1;
    faxHistoryAbortRef.current?.abort();
    setFaxHistoryLoading(false);
    ocrHistoryRequestRef.current += 1;
    ocrHistoryAbortRef.current?.abort();
    setOcrHistoryLoading(false);
    ocrDetailRequestRef.current += 1;
    ocrDetailAbortRef.current?.abort();
    rawInspectionRequestRef.current += 1;
    rawInspectionAbortRef.current?.abort();
    const requestedRevision = workflowRevisionRef.current?.revision;
    const displayParams = new URLSearchParams({scope: displayScope});
    if (selectedDocumentId && orderDetail?.id === orderId) displayParams.set("selected_document_id", selectedDocumentId);
    const inspectionRes = await apiClient.get<InspectionPayload>(`/orders/${orderId}/workflow-v2/display?${displayParams}`, {signal, timeout: CANONICAL_SOURCE_READ_TIMEOUT_MS}).catch(err=>{
      if (signal?.aborted) return null;
      if (refreshGeneration===refreshGenerationRef.current && requestedOrderId===activeOrderIdRef.current
        && ownsPageInput(own) && callerCurrent()) throw err;
      return null;
    });
    if (!inspectionRes) return;
    const workflowRes = {data: inspectionRes.data.workflow};
    const staleRead = refreshGeneration !== refreshGenerationRef.current
      || requestedOrderId !== activeOrderIdRef.current
      || !ownsPageInput(own) || !callerCurrent();
    if (staleRead) return;
    if (!workflowRes.data) throw new Error("workflow 読取応答が不正です。");
    const initial = displayScope === "initial";
    const initialStep = stepIndexForState(workflowRes.data.state);
    const expectedScope = initial ? (initialStep === 2 ? "ocr" : initialStep === 3 ? "sheet" : initialStep === 4 ? "output" : "summary") : displayScope;
    if (inspectionRes.data.display_scope !== expectedScope) throw new Error("表示範囲の読取応答が不正です。");
    if (initial && expectedScope !== "summary" && !inspectionRes.data.loaded_sections?.includes(expectedScope)) {
      throw new Error("表示範囲の読取応答が不完全です。");
    }
    if (!initial && displayScope !== "summary" && requestedRevision !== workflowRes.data.revision) {
      throw new Error("状態更新のため再読込が必要です。");
    }
    if (workflowRes.data.order_id !== requestedOrderId) {
      throw new Error("workflow 読取応答の注文が一致しません。");
    }
    const orderHeader = inspectionRes.data.order_header;
    if (!orderHeader || orderHeader.id !== requestedOrderId) {
      throw new Error("注文ヘッダーの読取応答が不正です。");
    }
    if (expectedJob!==null) {
      if ("executionKind" in expectedJob) {
        const actual = nativeOcrOwner(workflowRes.data.ocr_job, requestedOrderId);
        if (expectedJob.executionKind !== "native" || workflowRes.data.order_id !== requestedOrderId
            || !actual || actual.jobId !== expectedJob.jobId || actual.executionId !== expectedJob.executionId) return false;
      } else if (workflowRes.data.ocr_job && "native_ingest" in workflowRes.data.ocr_job
          || workflowRes.data.ocr_job?.ocr_job_id!==expectedJob.jobId
          || workflowRes.data.ocr_job?.workflow_attempt_id!==expectedJob.attemptId) return false;
    }
    const {ocr_candidates: candidates, ...inspectionData} = inspectionRes.data;
    if (expectedScope !== "summary" && expectedScope !== "output" && (!candidates || candidates.order_id !== requestedOrderId
      || !Array.isArray(candidates.results)
      || candidates.results.some(item => !item || typeof item.ocr_result_id !== "string")
      || typeof candidates.workflow_state !== "string"
      || !Array.isArray(candidates.blockers) || candidates.blockers.some(item => typeof item !== "string")
      || !(candidates.selected_ocr_result_id === null || typeof candidates.selected_ocr_result_id === "string")
      || !(candidates.candidate_template_version_id === null || typeof candidates.candidate_template_version_id === "string")
      || !Number.isInteger(candidates.hidden_template_mismatch_result_count)
      || candidates.hidden_template_mismatch_result_count < 0)) {
      throw new Error("OCR候補の読取応答が不正です。");
    }
    const adopted = adopt(() => {
      adoptReadWorkflow(workflowRes.data);
      setOrderDetail(orderHeader);
      if (inspectionRes.data.loaded_sections?.includes("sheet")) applyPreSaveState(
        inspectionRes.data.pre_save_checks || workflowRes.data.pre_save_checks || {},
        inspectionRes.data.pre_save_status || null,
      );
      if (canAdoptReadEditorInput("expandedCellCopy")) {
        setExpandedCellCopyMode(normalizeExpandedCellCopyMode(workflowRes.data.expanded_cell_copy_mode));
      }
      if (candidates) {
        setOcrResults(candidates.results);
        setOcrHistoryBeforeId(candidates.next_before_id || null);
      }
      setInspection((previous) => initial || displayScope === "summary" ? inspectionData : {...previous, ...inspectionData});
      if (initial || displayScope === "summary") {
        displayReadyRef.current = "";
        initialDisplayReadRef.current = initial ? {scope: expectedScope, revision: workflowRes.data.revision,
          order: own.context.orderId, document: own.context.documentId || String(orderHeader.current_version?.document_id
            || orderHeader.versions?.find((version) => version.is_current)?.document_id || "").trim(),
          route: own.context.route, auth: own.auth, inputGeneration: own.inputGeneration} : null;
        if (!candidates) {
          setOcrResults([]);
          setOcrHistoryBeforeId(null);
        }
        setDisplayEpoch((epoch) => epoch + 1);
      }
      rawInspectionRequestRef.current += 1;
      setRawInspection(null);
      const savedSheet = inspectionRes.data.saved_sheet?.sheet;
      const canReplaceSheet = !sheetDirtyRef.current && pendingSheetCellEditsRef.current.size === 0 && canAdoptReadEditorInput("sheet");
      if (inspectionRes.data.loaded_sections?.includes("sheet") && savedSheet && canReplaceSheet) {
        const normalizedSavedSheet = normalizeSheetPayload(savedSheet);
        if (!sameRecordedValue(sheetPayloadRef.current, normalizedSavedSheet)) {
          ++sheetEditGenerationRef.current;
        }
        setSheetPayload(normalizedSavedSheet);
        setSheetJsonStale(true);
      } else if (inspectionRes.data.loaded_sections?.includes("sheet") && !savedSheet && canReplaceSheet) {
        discardSheetDraft();
      }
      const confirmedContext = {
        facility_id: workflowRes.data.facility_id || "",
        week_start: workflowRes.data.week_start || "",
        week_end: workflowRes.data.week_end || "",
      };
      if (canAdoptReadEditorInput("context")) {
        setContextForm((current) => {
          if (confirmedContext.facility_id || confirmedContext.week_start || confirmedContext.week_end) {
            return confirmedContext;
          }
          if (current.facility_id || current.week_start || current.week_end) {
            return current;
          }
          return emptyContext;
        });
        const workflowWeekValue = weekValueFromRange(workflowRes.data.week_start, workflowRes.data.week_end);
        setWeekDraft((current) => workflowWeekValue || current || "");
      }
      return true;
    });
    if (adopted && rawInspectionOpenRef.current) void loadRawInspection(true);
    return adopted;
  };
    return refreshAll(...args as Parameters<typeof refreshAll>);
  }) as WorkflowRuntime["refreshAll"];

  const invokeRunAction = ((...args: any[]) => {
    const { setRawInspection, rawInspectionRequestRef, contextForm, busyGenerationRef, quadAliveRef, setBusy, setMessage, error, setError, setSheetConflict, setQuantityOutputBlocked, workflowRevisionRef, sheetAutoEditJobInputRef, pageOperationGenerationRef, capturePageOwner, ownsPageInput, confirmWorkflowReplacement, createActionBoundary, refreshAll, loadFacilityTemplateStatus, readSheetConflict, settleOwnedSheetJob } = runtime;
    const runAction = async (
    label: string,
    action: (boundary: {
      current: () => boolean;
      assertCurrent: () => void;
      adopt: ActionAdoption;
      captureContinuation: () => () => boolean;
    }) => Promise<void>,
    options: { successMessage?: string; nextStep?: number; refreshAfter?: boolean; replacesInput?: boolean; preservedEditor?: string } = {},
  ) => {
    if (workflowRevisionRef.current === null) {
      setError(WORKFLOW_READ_PENDING_MESSAGE);
      return;
    }
    const neededScope = visibleStep === 2 ? "ocr" : visibleStep === 3 ? "sheet" : visibleStep === 4 ? "output" : "summary";
    if (displayLoading || displayReadyRef.current !== neededScope) {
      setError("表示データの取得完了後に操作してください。");
      return;
    }
    if (options.replacesInput && !confirmWorkflowReplacement(options.preservedEditor)) return;
    const own=capturePageOwner(), operation=++pageOperationGenerationRef.current;
    if (!ownsPageInput(own)) { setError("注文・PDF・認証を確認してから操作してください。"); return; }
    setBusy(label);
    const busyOwner=busyGenerationRef.current;
    const { current, assertCurrent, adopt, captureContinuation } = createActionBoundary(
      () => operation === pageOperationGenerationRef.current && busyOwner === busyGenerationRef.current,
      () => operation === pageOperationGenerationRef.current,
    );
    rawInspectionRequestRef.current += 1;
    setRawInspection(null);
    setError("");
    setMessage("");
    setSheetConflict(null);
    setQuantityOutputBlocked(false);
    const sheetAction = label.startsWith("Step3 ") || label.startsWith("Step4 ");
    try {
      if (!current()) return;
      if (sheetAction && sheetAutoEditJobInputRef.current?.ownsContext()) {
        await settleOwnedSheetJob(adopt, current);
      }
      await action({ current, assertCurrent, adopt, captureContinuation });
      if (!current()) return;
      if (options.refreshAfter !== false) {
        await refreshAll(current, null, adopt);
      }
      if (!current()) return;
      if (options.nextStep) {
        setVisibleStep(options.nextStep);
      }
      setMessage(options.successMessage || `${label} が完了しました`);
    } catch (err: any) {
      if (!current()) return;
      const detail = err?.response?.data?.detail;
      if (sheetAction && (detail === "sheet_quantity_review_required" || detail?.error === "sheet_quantity_review_required")) {
        setQuantityOutputBlocked(true);
        setError(describeWorkflowBlocker("sheet_quantity_review_required"));
        return;
      }
      if (sheetAction && err?.response?.status === 409
        && detail?.error === "workflow_revision_conflict") {
        await readSheetConflict(current);
        if (current()) setError("注文の状態が変わりました。入力は保持しています。下の差分を確認してください。");
        return;
      }
      if (err?.response?.data?.detail === "facility_template_unresolved") {
        setVisibleStep(1);
        await refreshAll(current, null, adopt).catch(() => undefined);
        if (!current()) return;
        await loadFacilityTemplateStatus(contextForm.facility_id,current).catch(() => undefined);
      }
      if (!current()) return;
      // Step 4 owns this structured failure and retires it on a fresh display read.
      if ((label === "Step4 bagging" || label === "Step4 final confirm")
          && detail?.error === "menu_amount_unresolved"
          && detail.menu_amount_resolution?.status === "unresolved"
          && Array.isArray(detail.menu_amount_resolution.affected_lines)) return;
      setError(formatApiError(err, `${label} に失敗しました`));
    } finally {
      if (operation===pageOperationGenerationRef.current && busyOwner===busyGenerationRef.current && quadAliveRef.current) setBusy("");
    }
  };
    return runAction(...args as Parameters<typeof runAction>);
  }) as WorkflowRuntime["runAction"];

  const invokeRunOcr = ((...args: any[]) => {
    const { orderId, effectiveSelectedDocumentId, effectiveFaxRotation, executeWorkflowMutation, contextFacilityResolution, resolvedLlmModel, runAction } = runtime;
    const runOcr = () =>
    runAction(
      "Step1 OCR run",
      async ({ adopt }) => {
        if (contextFacilityResolution.status !== "ready") {
          throw new Error(canonicalFacilityResolutionMessage(contextFacilityResolution));
        }
        if (!effectiveSelectedDocumentId) throw new Error("選択PDFが未解決です。OCRを開始できません。");
        const payload: Record<string, unknown> = {
          stale_action: "retry",
          mode: ocrRunMode,
          document_id: effectiveSelectedDocumentId,
          ...(ocrRunMode === "hakodate" ? {rotation_degrees: effectiveFaxRotation} : {}),
        };
        if (ocrRunMode === "llm") {
          payload.llm_assist = true;
          payload.prompt_preset = llmPromptPreset;
          payload.ocr_provider = llmProvider;
          if (resolvedLlmModel) {
            payload.ocr_model = resolvedLlmModel;
          }
          if (ocrPrompt.trim()) {
            payload.ocr_prompt = ocrPrompt.trim();
          }
        }
        await executeWorkflowMutation("ocrRun", (config) => apiClient.post(`/orders/${orderId}/workflow-v2/ocr-runs`, {
          ...payload,
        }, config), adopt);
      },
      {
        successMessage: ocrRunMode === "llm" ? "Step1 AI OCR run が開始しました" : "Step1 OCR run が開始しました",
        nextStep: 2,
        replacesInput: true,
      },
    );
    return runOcr(...args as Parameters<typeof runOcr>);
  }) as WorkflowRuntime["runOcr"];

  const invokeSelectOcr = ((...args: any[]) => {
    const { orderId, executeWorkflowMutation, runAction } = runtime;
    const selectOcr = (ocrResultId: string) =>
    runAction(
      "Step2 OCR select",
      async ({ adopt }) => {
        await executeWorkflowMutation("ocrSelection", (config) => apiClient.post(`/orders/${orderId}/workflow-v2/ocr-results/${ocrResultId}/select`, undefined, config), adopt);
      },
      {
        successMessage: "正解OCRを選択しました",
        nextStep: 3,
        replacesInput: true,
      },
    );
    return selectOcr(...args as Parameters<typeof selectOcr>);
  }) as WorkflowRuntime["selectOcr"];

  const invokeDeleteOcr = ((...args: any[]) => {
    const { orderId, executeWorkflowMutation, runAction } = runtime;
    const deleteOcr = (ocrResultId: string) =>
    runAction("OCR result delete", async ({ adopt }) => {
      await executeWorkflowMutation("ocrDelete", (config) => apiClient.delete(`/orders/${orderId}/workflow-v2/ocr-results/${ocrResultId}`, config), adopt);
    }, { replacesInput: true });
    return deleteOcr(...args as Parameters<typeof deleteOcr>);
  }) as WorkflowRuntime["deleteOcr"];

  const invokeResetOcrSelection = ((...args: any[]) => {
    const { orderId, setError, workflowRevisionRef, quadAuth, hasUnsavedWorkflowInput } = runtime;
    const resetOcrSelection = () => {
    if (hasUnsavedWorkflowInput()) {
      setError("未保存の編集があります。保存してからOCR選択を解除してください。");
      return;
    }
    if (!orderId || workflowRevisionRef.current === null) return;
    setOcrResetPrompt({orderId,revision:workflowRevisionRef.current,auth:quadAuth()});
  };
    return resetOcrSelection(...args as Parameters<typeof resetOcrSelection>);
  }) as WorkflowRuntime["resetOcrSelection"];

  const invokeConfirmOcrReset = ((...args: any[]) => {
    const { orderId, setError, workflowRevisionRef, quadAuth, hasUnsavedWorkflowInput, executeWorkflowMutation, runAction } = runtime;
    const confirmOcrReset = () => {
    const prompt = ocrResetPrompt;
    setOcrResetPrompt(null);
    if (!prompt || prompt.orderId !== orderId || prompt.revision !== workflowRevisionRef.current || prompt.auth !== quadAuth()) {
      setError("確認中に注文の状態が変わりました。再読込してから確認してください。");
      return;
    }
    if (hasUnsavedWorkflowInput()) {
      setError("未保存の編集があります。保存してからOCR選択を解除してください。");
      return;
    }
    void runAction("OCR selection reset", async ({adopt}) => {
      await executeWorkflowMutation("ocrReset", config => apiClient.post(
        `/orders/${orderId}/workflow-v2/ocr-reset`, undefined, config), adopt);
    }, {replacesInput:true, nextStep:1, successMessage:"履歴を保持してOCR選択を解除し、要確認に戻しました"});
  };
    return confirmOcrReset(...args as Parameters<typeof confirmOcrReset>);
  }) as WorkflowRuntime["confirmOcrReset"];

  const invokeRestoreOcrSelection = ((...args: any[]) => {
    const { orderId, setError, hasUnsavedWorkflowInput, executeWorkflowMutation, runAction } = runtime;
    const restoreOcrSelection = () => {
    if (hasUnsavedWorkflowInput()) {setError("未保存の編集を保存してから選択を復元してください。");return;}
    void runAction("OCR selection restore", async ({adopt}) => {
      await executeWorkflowMutation("ocrRestore", config => apiClient.post(
        `/orders/${orderId}/workflow-v2/ocr-reset/restore`, undefined, config), adopt);
    }, {replacesInput:true,successMessage:"履歴に保持したOCRと保存シートの選択を復元しました"});
  };
    return restoreOcrSelection(...args as Parameters<typeof restoreOcrSelection>);
  }) as WorkflowRuntime["restoreOcrSelection"];

  return { workflow, setWorkflow, ocrResetPrompt, setOcrResetPrompt, workflowJobRef, ocrResults, setOcrResults, ocrCompletionRefreshRef, visibleStep, setVisibleStep, visibleStepReady, setVisibleStepReady, displayEpoch, setDisplayEpoch, displayLoading, setDisplayLoading, displayRequestRef, displayReadyRef, initialDisplayReadRef, summaryDocumentRef, storedPdfUrl, setPdfUrl, pdfError, setPdfError, refreshGenerationRef, ocrRunMode, setOcrRunMode, llmProvider, setLlmProvider, llmPromptPreset, setLlmPromptPreset, llmModelMode, setLlmModelMode, llmCustomModel, setLlmCustomModel, ocrPrompt, setOcrPrompt, captureActionInput: invokeCaptureActionInput, ownsActionInput: invokeOwnsActionInput, adoptReadWorkflow: invokeAdoptReadWorkflow, jumpToQuantityReview: invokeJumpToQuantityReview, resolveTargetOverlayBox: invokeResolveTargetOverlayBox, refreshAll: invokeRefreshAll, runAction: invokeRunAction, runOcr: invokeRunOcr, selectOcr: invokeSelectOcr, deleteOcr: invokeDeleteOcr, resetOcrSelection: invokeResetOcrSelection, confirmOcrReset: invokeConfirmOcrReset, restoreOcrSelection: invokeRestoreOcrSelection };
}

export function useOrderWorkflowEffect15(runtime: WorkflowRuntime) {
  const { router, orderId, setQuadReview, setQuadReviewLoading, setQuadReviewMessage, setManualQuadMode, setManualQuadPoints, setFaxRotation, setHeaderAxisReview, setRowAxisReview, setRecognitionReview, setRecognitionValues, busyGenerationRef, quadBusyOwnerRef, setBusy, effectiveSelectedDocumentId, quadSourceRef, workingInputGenerationRef, renderedInputGeneration, axisSourceRef, finishWorkflowEditorEdit } = runtime;
  useEffect(()=>{
    quadSourceRef.current=null; setQuadReview(null); setQuadReviewMessage(""); setQuadReviewLoading(false);
    setHeaderAxisReview(null); setRowAxisReview(null); setRecognitionReview(null); setRecognitionValues({});
    axisSourceRef.current={};
    if (renderedInputGeneration===workingInputGenerationRef.current) {
      setManualQuadPoints([]); setManualQuadMode(false); setFaxRotation(null); finishWorkflowEditorEdit("quad");
    }
    if (quadBusyOwnerRef.current===busyGenerationRef.current) setBusy("");
    quadBusyOwnerRef.current=null;
  },[orderId,effectiveSelectedDocumentId,router.asPath]);
}

export function useOrderWorkflowEffect19(runtime: WorkflowRuntime) {
  const { orderId, sheetPayload, visibleStep, displayLoading, displayReadyRef, quantityJumpRef, effectiveSelectedDocumentId } = runtime;
  useEffect(() => {
    const target = quantityJumpRef.current;
    if (!target || visibleStep !== 3 || displayLoading || displayReadyRef.current !== "sheet") return;
    quantityJumpRef.current = null;
    if (target.orderId !== orderId || target.documentId !== effectiveSelectedDocumentId) return;
    const first = pendingQuantities(sheetPayload)[0];
    if (!first) return;
    document.querySelector<HTMLInputElement>(
      `[data-sheet-row="${first.row_index}"][data-sheet-col="${first.col_index}"]`,
    )?.focus();
  }, [visibleStep, displayLoading, sheetPayload, orderId, effectiveSelectedDocumentId]);
}

export function useOrderWorkflowEffect20(runtime: WorkflowRuntime) {
  const { orderId, setFaxHistoryLoading, faxHistoryRequestRef, faxHistoryAbortRef, setOcrResults, setOcrHistoryBeforeId, setOcrHistoryLoading, ocrHistoryRequestRef, ocrHistoryAbortRef, setRawInspection, ocrCompletionRefreshRef, ocrDetailRequestRef, ocrDetailAbortRef, rawInspectionRequestRef, rawInspectionAbortRef, rawInspectionOpenRef, setSheetJson, setSheetJsonStale, setVisibleStepReady, displayRequestRef, displayReadyRef, initialDisplayReadRef, setSheetConflict, setQuantityOutputBlocked, quantityJumpRef, setSheetPayload, pendingSheetCellEditsRef, sheetDirtyRef, sheetEditGenerationRef, refreshGenerationRef, workflowEditorVersionsRef, setSheetDirty, setSheetAutoEditResult, setLocalAnomalyReview, setSelectedAutoEditIndex, setSelectedAnomalyIndex, sheetAutoEditJobInputRef } = runtime;
  useEffect(() => {
    refreshGenerationRef.current += 1;
    setVisibleStepReady(false);
    displayReadyRef.current = "";
    initialDisplayReadRef.current = null;
    displayRequestRef.current += 1;
    setOcrResults([]);
    faxHistoryRequestRef.current += 1;
    faxHistoryAbortRef.current?.abort();
    setFaxHistoryLoading(false);
    setOcrHistoryBeforeId(null);
    setOcrHistoryLoading(false);
    ocrHistoryRequestRef.current += 1;
    ocrHistoryAbortRef.current?.abort();
    sheetEditGenerationRef.current += 1;
    sheetDirtyRef.current = false;
    workflowEditorVersionsRef.current = {};
    sheetAutoEditJobInputRef.current = null;
    quantityJumpRef.current = null;
    setQuantityOutputBlocked(false);
    setSheetConflict(null);
    pendingSheetCellEditsRef.current.clear();
    ocrCompletionRefreshRef.current = null;
    ocrDetailRequestRef.current += 1;
    ocrDetailAbortRef.current?.abort();
    rawInspectionRequestRef.current += 1;
    rawInspectionAbortRef.current?.abort();
    rawInspectionOpenRef.current = false;
    setRawInspection(null);
    setSheetDirty(false);
    setSheetPayload(null);
    setSheetJson(formatJson(defaultSheet));
    setSheetJsonStale(false);
    setLocalAnomalyReview(null);
    setSheetAutoEditResult(null);
    setSelectedAnomalyIndex(null);
    setSelectedAutoEditIndex(null);
  }, [orderId]);
}

export function useOrderWorkflowEffect21(runtime: WorkflowRuntime) {
  const { faxHistoryRequestRef, faxHistoryAbortRef, ocrHistoryRequestRef, ocrHistoryAbortRef, ocrDetailRequestRef, ocrDetailAbortRef, rawInspectionRequestRef, rawInspectionAbortRef } = runtime;
  useEffect(() => () => {
    faxHistoryRequestRef.current += 1;
    faxHistoryAbortRef.current?.abort();
    ocrHistoryRequestRef.current += 1;
    ocrHistoryAbortRef.current?.abort();
    ocrDetailRequestRef.current += 1;
    ocrDetailAbortRef.current?.abort();
    rawInspectionRequestRef.current += 1;
    rawInspectionAbortRef.current?.abort();
  }, []);
}

export function useOrderWorkflowEffect22(runtime: WorkflowRuntime) {
  const { router, orderId, workflow, summaryDocumentRef, setError, currentDocumentId, effectiveSelectedDocumentId, capturePageOwner, ownsPageInput, refreshAll } = runtime;
  useEffect(() => {
    if (!orderId) return;
    const previous = summaryDocumentRef.current;
    summaryDocumentRef.current = {order: orderId, route: router.asPath, document: effectiveSelectedDocumentId};
    // Resolving the current document from this response is not a new selection.
    if (previous?.order === orderId && previous.route === router.asPath && !previous.document
        && effectiveSelectedDocumentId === currentDocumentId && workflow?.order_id === orderId
        && Number.isInteger(workflow.revision)) return;
    const own=capturePageOwner();
    let active=true;
    const controller = new AbortController();
    const current=()=>active && ownsPageInput(own);
    void refreshAll(current, null, (publish) => publish(), "initial", controller.signal).catch((err) => {
      if (current()) setError(formatApiError(err, "workflow-v2 の取得に失敗しました"));
    });
    return ()=>{active=false;controller.abort();};
  }, [orderId,effectiveSelectedDocumentId,router.asPath]);
}

export function useOrderWorkflowEffect23(runtime: WorkflowRuntime) {
  const { orderId, workflow, visibleStep, visibleStepReady, leavingAfterConfirmRef, displayEpoch, setDisplayLoading, displayRequestRef, displayReadyRef, initialDisplayReadRef, setError, workflowRevisionRef, capturePageOwner, ownsPageInput, refreshAll } = runtime;
  useEffect(() => {
    if (leavingAfterConfirmRef.current || !workflowRevisionRef.current || !visibleStepReady || !orderId || workflow?.order_id !== orderId || !Number.isInteger(workflow?.revision)) return;
    const scope = visibleStep === 2 ? "ocr" : visibleStep === 3 ? "sheet" : visibleStep === 4 ? "output" : null;
    if (!scope) { setDisplayLoading(false); displayReadyRef.current = "summary"; return; }
    const own = capturePageOwner();
    const request = ++displayRequestRef.current;
    const controller = new AbortController();
    let active = true;
    const current = () => active && request === displayRequestRef.current && ownsPageInput(own);
    setDisplayLoading(true);
    displayReadyRef.current = "";
    void (async () => {
      const initialRead = initialDisplayReadRef.current;
      const adopted = initialRead?.scope === scope && initialRead.revision === workflow.revision
        && initialRead.order === own.context.orderId && initialRead.document === own.context.documentId
        && initialRead.route === own.context.route && initialRead.auth === own.auth
        && initialRead.inputGeneration === own.inputGeneration
        ? true : await refreshAll(current, null, (publish) => publish(), scope, controller.signal);
      if (!adopted || !current()) return;
      if (initialDisplayReadRef.current === initialRead) initialDisplayReadRef.current = null;
      displayReadyRef.current = scope;
    })().catch((err) => {
      if (current() && !controller.signal.aborted) setError(formatApiError(err, "表示データの取得に失敗しました"));
    }).finally(() => {
      if (active && request === displayRequestRef.current) setDisplayLoading(false);
    });
    return () => { active = false; controller.abort(); };
  }, [orderId, workflow?.order_id, workflow?.revision, visibleStep, visibleStepReady, displayEpoch]);
}

export function useOrderWorkflowEffect24(runtime: WorkflowRuntime) {
  const { orderDetail, setQuadReview, setManualQuadPoints, selectedDocumentId, setSelectedDocumentId, documentVersionOptions, currentDocumentId } = runtime;
  useEffect(() => {
    if (!orderDetail || !currentDocumentId) return;
    if (!selectedDocumentId) {
      setQuadReview(null);
      setManualQuadPoints([]);
      setSelectedDocumentId(currentDocumentId);
      return;
    }
    if (
      documentVersionOptions.length
      && !documentVersionOptions.some((version) => String(version.document_id || "").trim() === selectedDocumentId)
    ) {
      setQuadReview(null);
      setManualQuadPoints([]);
      setSelectedDocumentId(currentDocumentId);
    }
  }, [currentDocumentId, documentVersionOptions, orderDetail, selectedDocumentId]);
}

export function useOrderWorkflowEffect25(runtime: WorkflowRuntime) {
  const { sheetAutoEditPollRef } = runtime;
  useEffect(() => () => {
    if (sheetAutoEditPollRef.current !== null) {
      window.clearTimeout(sheetAutoEditPollRef.current);
      sheetAutoEditPollRef.current = null;
    }
  }, []);
}

export function useOrderWorkflowEffect26(runtime: WorkflowRuntime) {
  const { router, orderId, workflow, setWorkflow, workflowJobRef, ocrCompletionRefreshRef, setError, refreshGenerationRef, workflowRevisionRef, effectiveSelectedDocumentId, capturePageOwner, ownsPageContext, ownsPageInput, refreshAll } = runtime;
  useEffect(() => {
    if (!orderId || workflow?.state !== "ocr_running") return undefined;
    const own=capturePageOwner();
    const jobId=workflow.ocr_job?.ocr_job_id;
    const attemptId=workflow.ocr_job?.workflow_attempt_id;
    const native = Boolean(workflow.ocr_job && "native_ingest" in workflow.ocr_job);
    const nativeOwner = native ? nativeOcrOwner(workflow.ocr_job, orderId) : null;
    if (typeof jobId!=="string" || !jobId || (native ? !nativeOwner || workflow.order_id!==orderId : typeof attemptId!=="string" || !attemptId)) {
      if (ownsPageContext(own)) setError("OCR進捗の実job IDまたはattempt IDが未記録です。進捗読取を停止しています。");
      return undefined;
    }
    let active=true;
    let polling=false;
    const progressController = new AbortController();
    const current=()=> {
      const recorded = workflowJobRef.current;
      if (!active || !ownsPageContext(own) || recorded.orderId!==own.context.orderId
          || recorded.jobId!==jobId || recorded.state!=="ocr_running") return false;
      if (!native) return !("native_ingest" in recorded) && recorded.attemptId===attemptId;
      if (recorded.workflowOrderId!==orderId) return false;
      const actual = nativeOcrOwner({ocr_job_id:recorded.jobId,order_id:recorded.jobOrderId,
        workflow_attempt_id:recorded.attemptId,native_ingest:recorded.native_ingest},orderId);
      return actual !== null && actual.executionId===nativeOwner?.executionId;
    };
    const timer = window.setInterval(() => {
      if (!current() || polling) return;
      polling=true;
      const readOwn=capturePageOwner();
      const readGeneration=refreshGenerationRef.current;
      const readRevision=workflowRevisionRef.current?.revision;
      const readCurrent=()=>current() && ownsPageInput(readOwn);
      const refreshProgress = async () => {
        const pendingRefresh=refreshAll(readCurrent, native ? nativeOwner! : {jobId,attemptId:attemptId as string});
        const refreshGeneration=refreshGenerationRef.current;
        try {
          return await pendingRefresh;
        } catch (err) {
          if (readCurrent() && refreshGeneration===refreshGenerationRef.current
              && workflowRevisionRef.current?.revision===readRevision) {
            setError(formatApiError(err, "OCR完了結果の取得に失敗しました"));
          }
          return false;
        }
      };
      void apiClient.get<Pick<WorkflowV2, "order_id" | "state" | "ocr_job" | "common_job_status"> & {workflow_revision?: number}>(
        `/orders/${orderId}/workflow-v2/ocr-progress`,
        {signal: progressController.signal},
      ).then(async (response) => {
        if (!readCurrent() || readGeneration !== refreshGenerationRef.current) return;
        const progress = response.data;
        const actual = native ? nativeOcrOwner(progress.ocr_job, orderId) : null;
        const owned = progress.order_id === orderId
          && progress.ocr_job?.ocr_job_id === jobId
          && (native ? actual?.executionId === nativeOwner?.executionId : progress.ocr_job?.workflow_attempt_id === attemptId);
        if (!owned && readCurrent()) {
          setError("OCR進捗のjobが変更、またはattemptが変更されました。元のjobの進捗読取を停止しています。");
          active=false; window.clearInterval(timer);
          return;
        }
        if (!owned) return;
        if (progress.workflow_revision !== workflowRevisionRef.current?.revision) {
          await refreshProgress();
          return;
        }
        if (progress.state === "ocr_running") {
          setWorkflow((currentWorkflow) => currentWorkflow?.order_id === orderId
            && currentWorkflow.revision === progress.workflow_revision
            ? {...currentWorkflow, ocr_job: progress.ocr_job, common_job_status: progress.common_job_status}
            : currentWorkflow);
          return;
        }
        const completionKey = `${jobId}:${native ? nativeOwner?.executionId : attemptId}`;
        if (ocrCompletionRefreshRef.current === completionKey) return;
        const accepted = await refreshProgress();
        if (accepted === true && readCurrent()) {
          ocrCompletionRefreshRef.current = completionKey;
          active=false;
          window.clearInterval(timer);
        }
      }).catch((err) => {
        if (!readCurrent() || readGeneration !== refreshGenerationRef.current) return;
        if (workflowRevisionRef.current?.revision !== readRevision) return;
        setError(formatApiError(err, "OCR進捗の取得に失敗しました"));
        const detail = err?.response?.data?.detail;
        if (typeof detail === "string" && (detail.startsWith("ocr_recorded_job_") || detail === "ocr_job_not_recorded")) {
          active=false; window.clearInterval(timer);
          setWorkflow(currentWorkflow => ownsPageInput(readOwn)
            && readGeneration === refreshGenerationRef.current
            && currentWorkflow?.order_id === orderId && currentWorkflow.revision === readRevision
            && currentWorkflow.ocr_job?.ocr_job_id === jobId
            && (native ? nativeOcrOwner(currentWorkflow.ocr_job, orderId)?.executionId === nativeOwner?.executionId
              : currentWorkflow.ocr_job?.workflow_attempt_id === attemptId)
            ? {...currentWorkflow, ocr_job: null, common_job_status: null, ocr_job_binding_error: detail}
            : currentWorkflow);
        }
      }).finally(() => {
        polling=false;
      });
    }, 3000);
    return () => {active=false;progressController.abort();window.clearInterval(timer);};
  }, [orderId,workflow?.order_id,workflow?.state,workflow?.ocr_job?.order_id,workflow?.ocr_job?.ocr_job_id,workflow?.ocr_job?.workflow_attempt_id,
    workflow?.ocr_job?.native_ingest?.mode,workflow?.ocr_job?.native_ingest?.intake_protocol,workflow?.ocr_job?.native_ingest?.execution_id,
    Boolean(workflow?.ocr_job && "native_ingest" in workflow.ocr_job),effectiveSelectedDocumentId,router.asPath]);
}

export function useOrderWorkflowEffect27(runtime: WorkflowRuntime) {
  const { router, orderId, visibleStep, effectiveSelectedDocumentId, loadQuadReview } = runtime;
  useEffect(() => {
    if (!router.isReady || !orderId || visibleStep !== 1.5) return;
    void loadQuadReview();
  }, [router.isReady, orderId, visibleStep,effectiveSelectedDocumentId]);
}

export function useOrderWorkflowEffect28(runtime: WorkflowRuntime) {
  const { router, orderId, visibleStep, effectiveSelectedDocumentId, loadHeaderAxisReview } = runtime;
  useEffect(() => {
    if (!router.isReady || !orderId || visibleStep !== 1.6) return;
    void loadHeaderAxisReview();
  }, [router.isReady, orderId, visibleStep,effectiveSelectedDocumentId]);
}

export function useOrderWorkflowEffect29(runtime: WorkflowRuntime) {
  const { router, orderId, visibleStep, effectiveSelectedDocumentId, loadRowAxisReview } = runtime;
  useEffect(() => {
    if (!router.isReady || !orderId || visibleStep !== 1.7) return;
    void loadRowAxisReview();
  }, [router.isReady, orderId, visibleStep,effectiveSelectedDocumentId]);
}

export function useOrderWorkflowEffect30(runtime: WorkflowRuntime) {
  const { setFacilityOptions, setFacilityOptionsLoading, setFacilityOptionsError } = runtime;
  useEffect(() => {
    let active = true;
    const loadFacilities = async () => {
      setFacilityOptionsLoading(true);
      setFacilityOptionsError("");
      try {
        const res = await apiClient.get("/facilities");
        if (!active) return;
        const raw = Array.isArray(res.data?.facilities) ? res.data.facilities : [];
        const normalized = raw
          .map((item: any) => ({
            id: String(item?.id || ""),
            name: String(item?.name || ""),
          }))
          .filter((item: FacilityOption) => item.id);
        normalized.sort((a: FacilityOption, b: FacilityOption) => (
          a.name.localeCompare(b.name, "ja") || a.id.localeCompare(b.id, "ja")
        ));
        setFacilityOptions(normalized);
      } catch {
        if (!active) return;
        setFacilityOptions([]);
        setFacilityOptionsError("施設一覧の取得に失敗しました。");
      } finally {
        if (active) setFacilityOptionsLoading(false);
      }
    };
    loadFacilities();
    return () => {
      active = false;
    };
  }, []);
}

export function useOrderWorkflowEffect32(runtime: WorkflowRuntime) {
  const { facilityTemplateColumnDraft, facilityTemplateSwapLeft, setFacilityTemplateSwapLeft, facilityTemplateSwapRight, setFacilityTemplateSwapRight } = runtime;
  useEffect(() => {
    const indices = new Set(facilityTemplateColumnDraft.map((column, idx) => String(column.index ?? idx)));
    if (facilityTemplateSwapLeft && !indices.has(facilityTemplateSwapLeft)) {
      setFacilityTemplateSwapLeft("");
    }
    if (facilityTemplateSwapRight && !indices.has(facilityTemplateSwapRight)) {
      setFacilityTemplateSwapRight("");
    }
  }, [facilityTemplateColumnDraft, facilityTemplateSwapLeft, facilityTemplateSwapRight]);
}

export function useOrderWorkflowEffect33(runtime: WorkflowRuntime) {
  const { router, orderId, workflow, setContextForm, setWeekDraft, setWeekOptions, setWeekOptionsLoading, setWeekOptionsError, visibleStep, visibleStepReady, canAdoptReadEditorInput } = runtime;
  useEffect(() => {
    if (!router.isReady || !orderId) return;
    let active = true;
    const loadWeekOptions = async () => {
      setWeekOptionsLoading(true);
      setWeekOptionsError("");
      try {
        const res = await apiClient.get(`/orders/${orderId}/week-options`);
        if (!active) return;
        const options = Array.isArray(res.data?.options)
          ? res.data.options
              .map((item: any) => ({
                week_id: normalizeWeekValue(item?.week_id),
                label: String(item?.label || item?.week_id || ""),
                date_from: typeof item?.date_from === "string" ? item.date_from : null,
                date_to: typeof item?.date_to === "string" ? item.date_to : null,
                selected: Boolean(item?.selected),
              }))
              .filter((item: WeekOption) => item.week_id)
          : [];
        setWeekOptions(options);
        if (!canAdoptReadEditorInput("context")) return;
        setWeekDraft((current) => {
          const currentNormalized = normalizeWeekValue(current);
          if (currentNormalized) return currentNormalized;
          const workflowWeekValue = weekValueFromRange(workflow?.week_start, workflow?.week_end);
          if (workflowWeekValue) return workflowWeekValue;
          const selectedOptionWeek = options.find((item: WeekOption) => item.selected)?.week_id || "";
          if (selectedOptionWeek) {
            const selectedRange = weekRangeFromValue(selectedOptionWeek);
            setContextForm((form) => (
              form.week_start || form.week_end
                ? form
                : { ...form, week_start: selectedRange.week_start, week_end: selectedRange.week_end }
            ));
          }
          return selectedOptionWeek;
        });
      } catch (err: any) {
        if (!active) return;
        if (err?.response?.status !== 404) {
          setWeekOptionsError("週候補の取得に失敗しました。必要なら例外範囲を設定してください。");
        }
        setWeekOptions([]);
      } finally {
        if (active) setWeekOptionsLoading(false);
      }
    };
    if (!visibleStepReady || visibleStep !== 1) return;
    loadWeekOptions();
    return () => {
      active = false;
    };
  }, [router.isReady, orderId, workflow?.week_end, workflow?.week_start, visibleStep, visibleStepReady]);
}

export function useOrderWorkflowEffect34(runtime: WorkflowRuntime) {
  const { workflow, setVisibleStep, setVisibleStepReady, geometryReviewStep, geometryReviewPending } = runtime;
  useEffect(() => {
    if (workflow?.state) {
      setVisibleStep(geometryReviewPending ? geometryReviewStep : stepIndexForState(workflow.state));
      setVisibleStepReady(true);
    }
  }, [workflow?.state, geometryReviewPending, geometryReviewStep]);
}

export function useOrderWorkflowEffect35(runtime: WorkflowRuntime) {
  const { visibleStep, step3LayoutMode, setOverlayImageSize, overlayImageRef, selectedOcrSheetReviewBaseUrl, selectedOcrOverlayUrl } = runtime;
  useEffect(() => {
    const syncOverlayImageSize = () => {
      const image = overlayImageRef.current;
      if (!image) return;
      setOverlayImageSize({
        naturalWidth: image.naturalWidth,
        naturalHeight: image.naturalHeight,
        width: image.clientWidth,
        height: image.clientHeight,
      });
    };
    syncOverlayImageSize();
    window.addEventListener("resize", syncOverlayImageSize);
    return () => window.removeEventListener("resize", syncOverlayImageSize);
  }, [selectedOcrOverlayUrl, selectedOcrSheetReviewBaseUrl, step3LayoutMode, visibleStep]);
}

export function useOrderWorkflowEffect36(runtime: WorkflowRuntime) {
  const { router, orderId, visibleStep, visibleStepReady, setPdfUrl, setPdfError, ocrPreviewMode, effectiveSelectedDocumentId, capturePageOwner, ownsPageContext, pdfSourceOwnerRef } = runtime;
  useEffect(() => {
    if (!router.isReady || !orderId || !visibleStepReady) return;
    const own=capturePageOwner();
    let active = true;
    let objectUrl = "";
    const current=()=>active && ownsPageContext(own);
    const retire=()=>{
      active=false;
      if (objectUrl) { URL.revokeObjectURL(objectUrl); objectUrl=""; }
      pdfSourceOwnerRef.current=null;
      setPdfUrl(""); setPdfError("");
    };
    const unsubscribe=subscribeBrowserSession(retire);
    router.events.on("routeChangeStart",retire);
    setPdfUrl("");
    setPdfError("");
    const needsOriginalPdf = visibleStep === 1 || visibleStep === 1.5
      || ((visibleStep === 2 || visibleStep === 3) && ocrPreviewMode === "original");
    if (!needsOriginalPdf) {
      return () => { active = false; unsubscribe(); router.events.off("routeChangeStart", retire); };
    }
    const controller = new AbortController();
    if (!current() || !own.context.documentId) {
      setPdfError("選択PDF・注文・認証を確認してから再取得してください。");
      return ()=>{active=false;unsubscribe();router.events.off("routeChangeStart",retire);};
    }
    apiClient
      .get<Blob>(`/orders/${own.context.orderId}/document`, {
        params: { document_id: own.context.documentId },
        responseType: "blob",
        signal: controller.signal,
      })
      .then((res) => {
        if (!current()) return;
        objectUrl = URL.createObjectURL(res.data);
        pdfSourceOwnerRef.current=own;
        setPdfUrl(objectUrl);
      })
      .catch((err) => {
        if (!current() || controller.signal.aborted) return;
        const status = err?.response?.status;
        setPdfError(status === 404 ? "原本FAX PDFを現在取得できません。" : "PDFの取得に失敗しました。");
      });
    return () => {
      active = false;
      controller.abort();
      if (objectUrl) URL.revokeObjectURL(objectUrl);
      unsubscribe(); router.events.off("routeChangeStart",retire);
    };
  }, [router.isReady, orderId, effectiveSelectedDocumentId,router.asPath,router.events,visibleStep,visibleStepReady,ocrPreviewMode]);
}
