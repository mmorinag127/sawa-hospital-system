import { type KeyboardEvent, type MouseEvent, useEffect, useMemo, useRef, useState } from "react";
import type { WorkflowV2, OrderVersion, OrderDetail, PreSaveChecks, PreSaveStatus, QuadReviewPayload, HeaderAxisReviewPayload, RecognitionReviewPayload, RowAxisReviewPayload, FacilitySuggestionCandidate, ContextSuggestion, OcrResult, InspectionPayload, SheetPayload, OcrNumericCellItem, SheetAutoEditPatch, SheetAutoEditResult, SheetAnomalyWarning, TargetCellMapItem, OverlayBox, ConfidenceDisplayMode, Step3LayoutMode, OcrPreviewMode, OcrRunMode, OutputPreviewType, OutputPreview, LlmPromptPreset, FacilityOption, FacilityTemplateStatus, ExpandedCellCopyMode, FacilityTemplateColumn, WeekOption, WorkflowRevisionToken } from "../../../features/orders/workflowTypes";
import { apiClient, hasActiveSessionAuthHeader } from "../../../services/apiClient";
import { formatJson, weekValueFromRange, weekRangeFromValue, describeWorkflowBlocker, stateLabel, formatFacilityLabel, contextSuggestionWeekValue, stepIndexForState, normalizeExpandedCellCopyMode, formatApiError } from "../helpers/formatting";
import type { WorkflowRuntime } from "../runtime";

export function useRecognitionReview(runtime: WorkflowRuntime) {

  const [recognitionReview, setRecognitionReview] = useState<RecognitionReviewPayload | null>(null);
  const [recognitionValues, setRecognitionValues] = useState<Record<string, string>>({});
  const [recognitionReviewMode, setRecognitionReviewMode] = useState<"resume" | "adopt">("resume");
  const invokeLoadRecognitionReview = ((...args: any[]) => {
    const { orderId, workflowRevisionRef, effectiveSelectedDocumentId, editorVersion, runAction } = runtime;
    const loadRecognitionReview = (mode: RecognitionReviewPayload["mode"], ocrResultId?: string) => runAction("セル画像取得", async ({assertCurrent, adopt}) => {
    const response = await apiClient.get<RecognitionReviewPayload>(`/orders/${orderId}/workflow-v2/recognition-review`,
      {params: {document_id: effectiveSelectedDocumentId, ocr_result_id: ocrResultId, mode}});
    assertCurrent();
    const review = response.data;
    if (review.order_id !== orderId || review.source_receipt?.selected_pdf_receipt?.document_id !== effectiveSelectedDocumentId
        || (ocrResultId !== undefined && review.source_receipt.recognition_evidence_run_id !== ocrResultId)
        || review.source_receipt.workflow_revision !== workflowRevisionRef.current?.revision || !Array.isArray(review.cells)
        || review.mode !== mode
        || review.mode !== review.source_receipt.recognition_mode
        || !Number.isInteger(review.retained_cell_count) || review.retained_cell_count < 0
        || new Set(review.cells.map(cell => cell.cell)).size !== review.cells.length) {
      throw new Error("注文・PDF・入力版が変わりました。再取得してください。");
    }
    adopt(() => {setRecognitionReview(review); setRecognitionValues({});});
  }, {refreshAfter: false, successMessage: "確認対象のセル画像を取得しました", replacesInput: editorVersion("recognition").dirty});
    return loadRecognitionReview(...args as Parameters<typeof loadRecognitionReview>);
  }) as WorkflowRuntime["loadRecognitionReview"];

  const invokeSaveRecognitionReview = ((...args: any[]) => {
    const { orderId, workflowRevisionRef, beginWorkflowEditorEdit, finishWorkflowEditorEdit, captureWorkflowInputVersion, workflowMutationConfig, adoptOwnWorkflowCommandResponse, runAction } = runtime;
    const saveRecognitionReview = () => runAction("セル訂正保存", async ({assertCurrent, adopt}) => {
    if (!recognitionReview || recognitionReview.order_id !== orderId
        || recognitionReview.source_receipt.workflow_revision !== workflowRevisionRef.current?.revision) {
      throw new Error("入力版が変わりました。セル画像を再取得してください。");
    }
    const captured = adopt(() => {beginWorkflowEditorEdit("recognition", true); return captureWorkflowInputVersion("recognition");});
    const response = await apiClient.put(`/orders/${orderId}/workflow-v2/recognition-review`,
      {source_receipt: recognitionReview.source_receipt, values: recognitionValues}, workflowMutationConfig(captured));
    assertCurrent();
    adopt(() => {
      if (!adoptOwnWorkflowCommandResponse(response.data, captured)) throw new Error("セル訂正中に入力が変更されました。");
      finishWorkflowEditorEdit("recognition"); setRecognitionReview(null); setRecognitionValues({});
    });
  }, {successMessage: "手入力を保存しました。OCR再実行から保存したセル対応で処理を再開できます"});
    return saveRecognitionReview(...args as Parameters<typeof saveRecognitionReview>);
  }) as WorkflowRuntime["saveRecognitionReview"];

  const invokeOpenRecognitionResume = ((...args: any[]) => {
    const { capturePageOwner, recognitionReviewOwnerRef, loadRecognitionReview } = runtime;
    const openRecognitionResume = (ocrResultId?: string, mode: RecognitionReviewPayload["mode"] = "diagnostic_subset/v1") => {
    setRecognitionReviewMode("resume");
    recognitionReviewOwnerRef.current = capturePageOwner();
    return loadRecognitionReview(mode, ocrResultId);
  };
    return openRecognitionResume(...args as Parameters<typeof openRecognitionResume>);
  }) as WorkflowRuntime["openRecognitionResume"];

  const invokeLoadRecognitionAcceptance = ((...args: any[]) => {
    const { orderId, workflowRevisionRef, effectiveSelectedDocumentId, capturePageOwner, recognitionReviewOwnerRef, editorVersion, runAction } = runtime;
    const loadRecognitionAcceptance = (ocrResultId: string) => runAction("セル画像取得", async ({assertCurrent, adopt}) => {
    if (editorVersion("sheet").dirty) throw new Error("未保存のシート編集があります。保存してから読み取り結果を確認してください。");
    const response = await apiClient.get<RecognitionReviewPayload>(`/orders/${orderId}/workflow-v2/recognition-review`,
      {params: {document_id: effectiveSelectedDocumentId, ocr_result_id: ocrResultId}});
    assertCurrent();
    const review = response.data;
    if (review.order_id !== orderId || review.source_receipt?.selected_pdf_receipt?.document_id !== effectiveSelectedDocumentId
        || (ocrResultId !== undefined && review.source_receipt.recognition_evidence_run_id !== ocrResultId)
        || review.source_receipt.workflow_revision !== workflowRevisionRef.current?.revision || !Array.isArray(review.cells)) {
      throw new Error("注文・PDF・入力版が変わりました。再取得してください。");
    }
    const reviewCells = review.review_cells;
    if (!reviewCells?.length
        || reviewCells.some(cell => !review.cells.some(image => image.cell === cell.sheet_cell))) {
      throw new Error("確認対象とセル画像が一致しません。再取得してください。");
    }
    adopt(() => {
      setRecognitionReviewMode("adopt");
      recognitionReviewOwnerRef.current = capturePageOwner();
      setRecognitionReview(review);
      setRecognitionValues(Object.fromEntries(reviewCells
        .filter(cell => /^[0-9]+$/.test(cell.raw_text)).map(cell => [cell.sheet_cell, cell.raw_text])));
    });
  }, {refreshAfter: false, successMessage: "確認対象のセル画像を取得しました"});
    return loadRecognitionAcceptance(...args as Parameters<typeof loadRecognitionAcceptance>);
  }) as WorkflowRuntime["loadRecognitionAcceptance"];

  const invokeAcceptRecognitionReview = ((...args: any[]) => {
    const { orderId, error, workflowRevisionRef, ownsPageContext, ownsPageInput, recognitionReviewOwnerRef, editorVersion, beginWorkflowEditorEdit, finishWorkflowEditorEdit, captureWorkflowInputVersion, workflowMutationConfig, adoptOwnWorkflowCommandResponse, executeWorkflowMutation, refreshAll, runAction } = runtime;
    const acceptRecognitionReview = () => runAction("確認した値を採用", async ({assertCurrent, adopt}) => {
    if (!recognitionReview || recognitionReview.order_id !== orderId
        || !recognitionReviewOwnerRef.current || !ownsPageInput(recognitionReviewOwnerRef.current)
        || recognitionReview.source_receipt.workflow_revision !== workflowRevisionRef.current?.revision) {
      throw new Error("入力版が変わりました。セル画像を再取得してください。");
    }
    if (editorVersion("sheet").dirty) throw new Error("未保存のシート編集があります。先に保存してください。");
    const captured = adopt(() => {beginWorkflowEditorEdit("recognition", true); return captureWorkflowInputVersion("recognition");});
    const response = await apiClient.put(`/orders/${orderId}/workflow-v2/recognition-review/accept`,
      {source_receipt: recognitionReview.source_receipt, values: recognitionValues}, workflowMutationConfig(captured));
    assertCurrent();
    adopt(() => {
      if (!adoptOwnWorkflowCommandResponse(response.data, captured)) throw new Error("セル訂正中に入力が変更されました。");
      finishWorkflowEditorEdit("recognition"); setRecognitionReview(null); setRecognitionValues({});
    });
    const identity = recognitionReview.source_receipt.recognition_evidence_run_id;
    if (!identity) throw new Error("確認対象のOCR結果がありません。");
    assertCurrent();
    try {
      await executeWorkflowMutation("ocrSelection", config => apiClient.post(
        `/orders/${orderId}/workflow-v2/ocr-results/${identity}/select`, undefined, config), adopt);
    } catch (error) {
      assertCurrent();
      await refreshAll(() => recognitionReviewOwnerRef.current !== null && ownsPageContext(recognitionReviewOwnerRef.current), null, adopt);
      assertCurrent();
      throw new Error(`確認した値は保存済みですが、正解OCRの選択は完了していません。${formatApiError(error, "選択を再確認してください")}`);
    }
  }, {successMessage: "確認した値を採用し、正解OCRを選択しました", nextStep: 3});
    return acceptRecognitionReview(...args as Parameters<typeof acceptRecognitionReview>);
  }) as WorkflowRuntime["acceptRecognitionReview"];

  const invokeCanEditRecognitionReview = ((...args: any[]) => {
    const { workflowRevisionRef, ownsPageInput, recognitionReviewOwnerRef } = runtime;
    const canEditRecognitionReview = () => recognitionReview !== null && recognitionReviewOwnerRef.current !== null
    && ownsPageInput(recognitionReviewOwnerRef.current)
    && recognitionReview.source_receipt.workflow_revision === workflowRevisionRef.current?.revision;
    return canEditRecognitionReview(...args as Parameters<typeof canEditRecognitionReview>);
  }) as WorkflowRuntime["canEditRecognitionReview"];

  const invokeBeginRecognitionEdit = ((...args: any[]) => {
    const { capturePageOwner, recognitionReviewOwnerRef, beginWorkflowEditorEdit, canEditRecognitionReview } = runtime;
    const beginRecognitionEdit = () => {
    if (!canEditRecognitionReview()) return false;
    beginWorkflowEditorEdit("recognition");
    recognitionReviewOwnerRef.current = capturePageOwner();
    return true;
  };
    return beginRecognitionEdit(...args as Parameters<typeof beginRecognitionEdit>);
  }) as WorkflowRuntime["beginRecognitionEdit"];

  const invokeCloseRecognitionReview = ((...args: any[]) => {
    const { busy, editorVersion, finishWorkflowEditorEdit } = runtime;
    const closeRecognitionReview = () => {
    if (busy) return;
    if (editorVersion("recognition").dirty && !window.confirm("未保存のセル訂正を破棄しますか？")) return;
    finishWorkflowEditorEdit("recognition");
    setRecognitionReview(null);
    setRecognitionValues({});
  };
    return closeRecognitionReview(...args as Parameters<typeof closeRecognitionReview>);
  }) as WorkflowRuntime["closeRecognitionReview"];

  return { recognitionReview, setRecognitionReview, recognitionValues, setRecognitionValues, recognitionReviewMode, setRecognitionReviewMode, loadRecognitionReview: invokeLoadRecognitionReview, saveRecognitionReview: invokeSaveRecognitionReview, openRecognitionResume: invokeOpenRecognitionResume, loadRecognitionAcceptance: invokeLoadRecognitionAcceptance, acceptRecognitionReview: invokeAcceptRecognitionReview, canEditRecognitionReview: invokeCanEditRecognitionReview, beginRecognitionEdit: invokeBeginRecognitionEdit, closeRecognitionReview: invokeCloseRecognitionReview };
}
