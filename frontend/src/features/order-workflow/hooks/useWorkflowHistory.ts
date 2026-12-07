import { type KeyboardEvent, type MouseEvent, useEffect, useMemo, useRef, useState } from "react";
import type { WorkflowV2, OrderVersion, OrderDetail, PreSaveChecks, PreSaveStatus, QuadReviewPayload, HeaderAxisReviewPayload, RecognitionReviewPayload, RowAxisReviewPayload, FacilitySuggestionCandidate, ContextSuggestion, OcrResult, InspectionPayload, SheetPayload, OcrNumericCellItem, SheetAutoEditPatch, SheetAutoEditResult, SheetAnomalyWarning, TargetCellMapItem, OverlayBox, ConfidenceDisplayMode, Step3LayoutMode, OcrPreviewMode, OcrRunMode, OutputPreviewType, OutputPreview, LlmPromptPreset, FacilityOption, FacilityTemplateStatus, ExpandedCellCopyMode, FacilityTemplateColumn, WeekOption, WorkflowRevisionToken } from "../../../features/orders/workflowTypes";
import { formatJson, weekValueFromRange, weekRangeFromValue, describeWorkflowBlocker, stateLabel, formatFacilityLabel, contextSuggestionWeekValue, stepIndexForState, normalizeExpandedCellCopyMode, formatApiError } from "../helpers/formatting";
import { apiClient, hasActiveSessionAuthHeader } from "../../../services/apiClient";
import { emptyContext, defaultSheet, DEFAULT_HEADER_AXIS_REQUEST_TIMEOUT_MS, WORKFLOW_READ_PENDING_MESSAGE, CANONICAL_SOURCE_READ_TIMEOUT_MS, MAX_HEADER_AXIS_REQUEST_TIMEOUT_MS, MIN_HEADER_AXIS_REQUEST_TIMEOUT_MS, baseStepLabels, HAKODATE_REVIEW_CANVAS, AI_REVIEW_REQUEST_TIMEOUT_MS, recognitionReviewReason } from "../constants";
import type { WorkflowRuntime } from "../runtime";

export function useWorkflowHistory(runtime: WorkflowRuntime) {

  const [orderDetail, setOrderDetail] = useState<OrderDetail | null>(null);
  const [faxHistoryLoading, setFaxHistoryLoading] = useState(false);
  const faxHistoryRequestRef = useRef(0);
  const faxHistoryAbortRef = useRef<AbortController | null>(null);
  const [ocrHistoryBeforeId, setOcrHistoryBeforeId] = useState<string | null>(null);
  const [ocrHistoryLoading, setOcrHistoryLoading] = useState(false);
  const ocrHistoryRequestRef = useRef(0);
  const ocrHistoryAbortRef = useRef<AbortController | null>(null);
  const [inspection, setInspection] = useState<InspectionPayload | null>(null);
  const [rawInspection, setRawInspection] = useState<InspectionPayload | null>(null);
  const ocrDetailRequestRef = useRef(0);
  const ocrDetailAbortRef = useRef<AbortController | null>(null);
  const rawInspectionRequestRef = useRef(0);
  const rawInspectionAbortRef = useRef<AbortController | null>(null);
  const rawInspectionOpenRef = useRef(false);
  const rawInspectionJson = useMemo(() => rawInspection ? formatJson(rawInspection) : "", [rawInspection]);
  const invokeLoadFaxHistoryPage = ((...args: any[]) => {
    const { orderId, error, setError, refreshGenerationRef, workflowRevisionRef, currentDocumentId, capturePageOwner, ownsPageInput } = runtime;
    const loadFaxHistoryPage = async () => {
    const cursor = orderDetail?.versions_next_before_id;
    if (!cursor || faxHistoryLoading) return;
    const own = capturePageOwner();
    const generation = refreshGenerationRef.current;
    const revision = workflowRevisionRef.current?.revision ?? 0;
    const currentDocument = currentDocumentId;
    const request = ++faxHistoryRequestRef.current;
    faxHistoryAbortRef.current?.abort();
    const controller = new AbortController();
    faxHistoryAbortRef.current = controller;
    const isCurrent = () => !controller.signal.aborted && request === faxHistoryRequestRef.current
      && ownsPageInput(own) && generation === refreshGenerationRef.current
      && revision === (workflowRevisionRef.current?.revision ?? 0);
    if (!isCurrent()) return;
    setFaxHistoryLoading(true);
    try {
      const response = await apiClient.get<{order_id: string; workflow_revision: number;
        items: OrderVersion[]; total: number; next_before_id: string | null; current_version: OrderVersion | null}>(
        `/orders/${orderId}/versions?before_id=${encodeURIComponent(cursor)}&expected_workflow_revision=${revision}`,
        {signal: controller.signal, timeout: CANONICAL_SOURCE_READ_TIMEOUT_MS});
      if (!isCurrent()) return;
      const page = response.data;
      if (page.order_id !== own.context.orderId || page.workflow_revision !== revision
        || !Array.isArray(page.items) || page.items.some(item => typeof item?.id !== "string"
          || typeof item.document_id !== "string") || page.next_before_id === cursor
        || String(page.current_version?.document_id || "") !== currentDocument) {
        throw new Error("FAX履歴が更新されました。再読込してください。");
      }
      setOrderDetail(current => {
        if (!current || !isCurrent()) return current;
        const existing = new Set((current.versions || []).map(item => item.id));
        return {...current, versions: [...(current.versions || []), ...page.items.filter(item => !existing.has(item.id))],
          version_count: page.total, versions_next_before_id: page.next_before_id};
      });
    } catch (error) {
      if (isCurrent()) setError(formatApiError(error, "FAX履歴の取得に失敗しました"));
    } finally {
      if (request === faxHistoryRequestRef.current) setFaxHistoryLoading(false);
    }
  };
    return loadFaxHistoryPage(...args as Parameters<typeof loadFaxHistoryPage>);
  }) as WorkflowRuntime["loadFaxHistoryPage"];

  const invokeLoadOcrHistoryPage = ((...args: any[]) => {
    const { orderId, workflow, setOcrResults, error, setError, refreshGenerationRef, workflowRevisionRef, capturePageOwner, ownsPageInput } = runtime;
    const loadOcrHistoryPage = async () => {
    if (!ocrHistoryBeforeId || ocrHistoryLoading) return;
    const own = capturePageOwner();
    const generation = refreshGenerationRef.current;
    const revision = workflowRevisionRef.current?.revision;
    const cursor = ocrHistoryBeforeId;
    const request = ++ocrHistoryRequestRef.current;
    ocrHistoryAbortRef.current?.abort();
    const controller = new AbortController();
    ocrHistoryAbortRef.current = controller;
    const isCurrent = () => !controller.signal.aborted && request === ocrHistoryRequestRef.current
      && ownsPageInput(own) && generation === refreshGenerationRef.current
      && revision === workflowRevisionRef.current?.revision;
    if (!isCurrent()) return;
    setOcrHistoryLoading(true);
    try {
      const response = await apiClient.get<InspectionPayload>(
        `/orders/${orderId}/workflow-v2/display?scope=ocr&history_before_id=${encodeURIComponent(cursor)}`,
        {signal: controller.signal, timeout: CANONICAL_SOURCE_READ_TIMEOUT_MS},
      );
      if (!isCurrent()) return;
      const candidates = response.data.ocr_candidates;
      if (response.data.workflow?.revision !== revision || response.data.workflow?.order_id !== own.context.orderId
          || candidates?.order_id !== own.context.orderId || !Array.isArray(candidates.results)
          || candidates.results.some(item => typeof item?.ocr_result_id !== "string")
          || candidates.next_before_id === cursor) throw new Error("OCR履歴が更新されました。再読込してください。");
      setOcrResults(current => {
        const existing = new Set(current.map(item => item.ocr_result_id));
        return [...current, ...candidates.results.filter(item => !existing.has(item.ocr_result_id))];
      });
      setOcrHistoryBeforeId(candidates.next_before_id || null);
    } catch (error) {
      if (isCurrent()) setError(formatApiError(error, "OCR履歴の取得に失敗しました"));
    } finally {
      if (request === ocrHistoryRequestRef.current) setOcrHistoryLoading(false);
    }
  };
    return loadOcrHistoryPage(...args as Parameters<typeof loadOcrHistoryPage>);
  }) as WorkflowRuntime["loadOcrHistoryPage"];

  const invokeLoadOcrResultDetail = ((...args: any[]) => {
    const { orderId, setOcrResults, refreshGenerationRef, workflowRevisionRef, capturePageOwner, ownsPageInput } = runtime;
    const loadOcrResultDetail = async (ocrResultId: string, callerCurrent: () => boolean = () => true) => {
    if (!orderId) return null;
    const own = capturePageOwner();
    if (!ownsPageInput(own) || !callerCurrent()) return null;
    const revision = workflowRevisionRef.current?.revision;
    const refreshGeneration = refreshGenerationRef.current;
    ocrDetailAbortRef.current?.abort();
    const controller = new AbortController();
    const request = ++ocrDetailRequestRef.current;
    ocrDetailAbortRef.current = controller;
    let response: {data: OcrResult & {workflow_revision?: number}};
    try {
      response = await apiClient.get<OcrResult & {workflow_revision?: number}>(
        `/orders/${orderId}/workflow-v2/inspection-detail/${ocrResultId}`, {signal: controller.signal},
      );
    } catch (err) {
      if (controller.signal.aborted || request !== ocrDetailRequestRef.current
        || !ownsPageInput(own) || !callerCurrent()) return null;
      throw err;
    }
    if (!ownsPageInput(own) || !callerCurrent() || request !== ocrDetailRequestRef.current) return null;
    if (refreshGeneration !== refreshGenerationRef.current || response.data.ocr_result_id !== ocrResultId
      || response.data.workflow_revision !== revision || workflowRevisionRef.current?.revision !== revision) {
      throw new Error("状態更新のため再読込が必要です。");
    }
    setOcrResults((current) => current.map((item) => item.ocr_result_id === ocrResultId ? {...response.data, detail_state: undefined} : item));
    return response.data;
  };
    return loadOcrResultDetail(...args as Parameters<typeof loadOcrResultDetail>);
  }) as WorkflowRuntime["loadOcrResultDetail"];

  const invokeLoadRawInspection = ((...args: any[]) => {
    const { orderId, workflow, setError, refreshGenerationRef, workflowRevisionRef, capturePageOwner, ownsPageInput } = runtime;
    const loadRawInspection = async (open: boolean) => {
    rawInspectionOpenRef.current = open;
    if (!open) {
      rawInspectionRequestRef.current += 1;
      rawInspectionAbortRef.current?.abort();
      rawInspectionAbortRef.current = null;
      setRawInspection(null);
      return;
    }
    if (!orderId) return;
    const own = capturePageOwner();
    const request = ++rawInspectionRequestRef.current;
    const refreshGeneration = refreshGenerationRef.current;
    const revision = workflowRevisionRef.current?.revision;
    rawInspectionAbortRef.current?.abort();
    const controller = new AbortController();
    rawInspectionAbortRef.current = controller;
    try {
      const response = await apiClient.get<InspectionPayload>(`/orders/${orderId}/workflow-v2/inspection?history_details=true`, {signal: controller.signal, timeout: CANONICAL_SOURCE_READ_TIMEOUT_MS});
      if (!ownsPageInput(own) || request !== rawInspectionRequestRef.current
        || !rawInspectionOpenRef.current) return;
      if (refreshGeneration !== refreshGenerationRef.current || response.data.order_id !== orderId
        || response.data.workflow?.revision !== revision || workflowRevisionRef.current?.revision !== revision) {
        setError("状態更新のため再読込が必要です。");
        return;
      }
      setRawInspection(response.data);
    } catch (err) {
      if (ownsPageInput(own) && request === rawInspectionRequestRef.current && rawInspectionOpenRef.current
        && !controller.signal.aborted) setError(formatApiError(err, "raw JSON の取得に失敗しました"));
    }
  };
    return loadRawInspection(...args as Parameters<typeof loadRawInspection>);
  }) as WorkflowRuntime["loadRawInspection"];

  return { orderDetail, setOrderDetail, faxHistoryLoading, setFaxHistoryLoading, faxHistoryRequestRef, faxHistoryAbortRef, ocrHistoryBeforeId, setOcrHistoryBeforeId, ocrHistoryLoading, setOcrHistoryLoading, ocrHistoryRequestRef, ocrHistoryAbortRef, inspection, setInspection, rawInspection, setRawInspection, ocrDetailRequestRef, ocrDetailAbortRef, rawInspectionRequestRef, rawInspectionAbortRef, rawInspectionOpenRef, rawInspectionJson, loadFaxHistoryPage: invokeLoadFaxHistoryPage, loadOcrHistoryPage: invokeLoadOcrHistoryPage, loadOcrResultDetail: invokeLoadOcrResultDetail, loadRawInspection: invokeLoadRawInspection };
}
