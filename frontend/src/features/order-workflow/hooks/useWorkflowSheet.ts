import { type KeyboardEvent, type MouseEvent, useEffect, useMemo, useRef, useState } from "react";
import { formatJson, weekValueFromRange, weekRangeFromValue, describeWorkflowBlocker, stateLabel, formatFacilityLabel, contextSuggestionWeekValue, stepIndexForState, normalizeExpandedCellCopyMode, formatApiError } from "../helpers/formatting";
import { emptyContext, defaultSheet, DEFAULT_HEADER_AXIS_REQUEST_TIMEOUT_MS, WORKFLOW_READ_PENDING_MESSAGE, CANONICAL_SOURCE_READ_TIMEOUT_MS, MAX_HEADER_AXIS_REQUEST_TIMEOUT_MS, MIN_HEADER_AXIS_REQUEST_TIMEOUT_MS, baseStepLabels, HAKODATE_REVIEW_CANVAS, AI_REVIEW_REQUEST_TIMEOUT_MS, recognitionReviewReason } from "../constants";
import type { WorkflowV2, OrderVersion, OrderDetail, PreSaveChecks, PreSaveStatus, QuadReviewPayload, HeaderAxisReviewPayload, RecognitionReviewPayload, RowAxisReviewPayload, FacilitySuggestionCandidate, ContextSuggestion, OcrResult, InspectionPayload, SheetPayload, OcrNumericCellItem, SheetAutoEditPatch, SheetAutoEditResult, SheetAnomalyWarning, TargetCellMapItem, OverlayBox, ConfidenceDisplayMode, Step3LayoutMode, OcrPreviewMode, OcrRunMode, OutputPreviewType, OutputPreview, LlmPromptPreset, FacilityOption, FacilityTemplateStatus, ExpandedCellCopyMode, FacilityTemplateColumn, WeekOption, WorkflowRevisionToken } from "../../../features/orders/workflowTypes";
import { editableQuantities, isNumericQuantity, isQuantityField, pendingQuantities, quantityReview } from "../../../features/orders/sheetQuantities";
import { apiClient, hasActiveSessionAuthHeader } from "../../../services/apiClient";
import { isLockedSheetField, classificationVisible, normalizeSheetPayload } from "../helpers/sheet";
import { removeItemsForSheetCell, removeFirstMatchingItem, sameSheetPatchTarget, anomalyReviewWithoutWarning } from "../helpers/anomaly";
import { resolveCanonicalFacility, canonicalFacilityResolutionMessage, isPositiveWorkflowRevision, sameRecordedValue, sameQuadOverrideSource, workflowRevisionTokenFromRead } from "../../../features/orders/workflowContracts";
import type { WorkflowRuntime, ActionAdoption, OwnedSheetJob, SheetJobRead } from "../runtime";

export function useWorkflowSheet(runtime: WorkflowRuntime) {
const { orderId } = runtime;

  const [sheetJson, setSheetJson] = useState(formatJson(defaultSheet));
  const [sheetJsonStale, setSheetJsonStale] = useState(false);
  const [sheetPayload, setSheetPayloadState] = useState<SheetPayload | null>(null);
  const [sheetConflict, setSheetConflict] = useState<{ orderId: string; documentId: string; revision: number | null; details: string[] } | null>(null);
  const [quantityOutputBlocked, setQuantityOutputBlocked] = useState(false);
  const quantityJumpRef = useRef<{orderId: string; documentId: string} | null>(null);
  const [step3LayoutMode, setStep3LayoutMode] = useState<Step3LayoutMode>("side-by-side");
  const [ocrPreviewMode, setOcrPreviewMode] = useState<OcrPreviewMode>("overlay");
  const [preSaveChecks, setPreSaveChecks] = useState<PreSaveChecks>({});
  const [preSaveStatus, setPreSaveStatus] = useState<PreSaveStatus>({});
  const [focusedSheetCell, setFocusedSheetCell] = useState<{ rowIndex: number; colIndex: number } | null>(null);
  const sheetPayloadRef = useRef<SheetPayload | null>(null);
  const pendingSheetCellEditsRef = useRef<Map<string, { rowIndex: number; colIndex: number; value: string }>>(new Map());
  const sheetDirtyRef = useRef(false);
  const sheetEditGenerationRef = useRef(0);
  const [sheetDirty, setSheetDirty] = useState(false);
  const [ocrConfidenceDisplayMode, setOcrConfidenceDisplayMode] = useState<ConfidenceDisplayMode>("strict");
  const [sheetAutoEditResult, setSheetAutoEditResult] = useState<SheetAutoEditResult | null>(null);
  const [localAnomalyReview, setLocalAnomalyReview] = useState<Record<string, unknown> | null>(null);
  const [selectedAutoEditIndex, setSelectedAutoEditIndex] = useState<number | null>(null);
  const [selectedAnomalyIndex, setSelectedAnomalyIndex] = useState<number | null>(null);
  const [columnFillTarget, setColumnFillTarget] = useState<string>("");
  const [columnFillValue, setColumnFillValue] = useState<string>("");
  const [swapLeftColumn, setSwapLeftColumn] = useState<string>("");
  const [swapRightColumn, setSwapRightColumn] = useState<string>("");
  const [overlayImageSize, setOverlayImageSize] = useState({ naturalWidth: 0, naturalHeight: 0, width: 0, height: 0 });
  const overlayImageRef = useRef<HTMLImageElement | null>(null);
  const sheetAutoEditPollRef = useRef<number | null>(null);
  const sheetAutoEditJobInputRef = useRef<{
    jobId: string;
    orderId: string;
    sheetGeneration: number;
    editorGeneration: number;
    baseRevision: number | null;
    isCurrent: (() => boolean) | null;
    ownsContext: () => boolean;
    selectedOcrResultId: string | null | undefined;
  } | null>(null);
  const invokeSetSheetPayload = ((...args: any[]) => {
        const setSheetPayload = (value: SheetPayload | null | ((current: SheetPayload | null) => SheetPayload | null)) => {
    const rawNext = typeof value === "function" ? value(sheetPayloadRef.current) : value;
    const next = rawNext ? editableQuantities(rawNext) : null;
    sheetPayloadRef.current = next;
    setSheetPayloadState(next);
  };
    return setSheetPayload(...args as Parameters<typeof setSheetPayload>);
  }) as WorkflowRuntime["setSheetPayload"];

  const invokeInvalidateSheetPreSaveChecks = ((...args: any[]) => {
        const invalidateSheetPreSaveChecks = () => {
    setPreSaveChecks({});
    setPreSaveStatus({});
  };
    return invalidateSheetPreSaveChecks(...args as Parameters<typeof invalidateSheetPreSaveChecks>);
  }) as WorkflowRuntime["invalidateSheetPreSaveChecks"];

  const invokeMarkSheetDirty = ((...args: any[]) => {
    const { beginWorkflowEditorEdit } = runtime;
    const markSheetDirty = () => {
    sheetEditGenerationRef.current += 1;
    beginWorkflowEditorEdit("sheet");
    sheetDirtyRef.current = true;
    setSheetDirty(true);
  };
    return markSheetDirty(...args as Parameters<typeof markSheetDirty>);
  }) as WorkflowRuntime["markSheetDirty"];

  const invokeMarkSheetJsonStale = ((...args: any[]) => {
    const { markSheetDirty } = runtime;
    const markSheetJsonStale = () => {
    markSheetDirty();
    setSheetJsonStale(true);
  };
    return markSheetJsonStale(...args as Parameters<typeof markSheetJsonStale>);
  }) as WorkflowRuntime["markSheetJsonStale"];

  const invokeMarkSheetClean = ((...args: any[]) => {
    const { finishWorkflowEditorEdit } = runtime;
    const markSheetClean = () => {
    finishWorkflowEditorEdit("sheet");
    sheetDirtyRef.current = false;
    setSheetDirty(false);
  };
    return markSheetClean(...args as Parameters<typeof markSheetClean>);
  }) as WorkflowRuntime["markSheetClean"];

  const invokeExecuteSheetValidation = ((...args: any[]) => {
    const { error, editorVersion, beginWorkflowEditorEdit, finishWorkflowEditorEdit, captureWorkflowInputVersion, workflowMutationConfig, adoptOwnWorkflowCommandResponse } = runtime;
    const executeSheetValidation = async <T extends { data: unknown }>(
    request: (config: ReturnType<typeof workflowMutationConfig>) => Promise<T>,
    onSuccess: ((captured: ReturnType<typeof captureWorkflowInputVersion>, response: T) => void) | undefined,
    adopt: ActionAdoption,
  ) => {
    const wasDirty = editorVersion("sheet").dirty;
    const captured = adopt(() => {
      if (!wasDirty) beginWorkflowEditorEdit("sheet", true);
      return captureWorkflowInputVersion("sheet");
    });
    let response: T;
    try {
      response = await request(workflowMutationConfig(captured));
    } catch (error) {
      if (!wasDirty) adopt(() => finishWorkflowEditorEdit("sheet"));
      throw error;
    }
    adopt(() => {
      if (!adoptOwnWorkflowCommandResponse(response.data, captured)) {
        throw new Error("シート確認中に注文または入力が変更されました。再読込してから操作してください。");
      }
      onSuccess?.(captured, response);
      if (!wasDirty) finishWorkflowEditorEdit("sheet");
    });
    return response;
  };
    return executeSheetValidation(...args as Parameters<typeof executeSheetValidation>);
  }) as WorkflowRuntime["executeSheetValidation"];

  const invokeDiscardSheetDraft = ((...args: any[]) => {
    const { setSheetPayload, markSheetClean } = runtime;
    const discardSheetDraft = () => {
    sheetEditGenerationRef.current += 1;
    pendingSheetCellEditsRef.current.clear();
    markSheetClean();
    setSheetPayload(null);
    setSheetJson(formatJson(defaultSheet));
    setSheetJsonStale(false);
  };
    return discardSheetDraft(...args as Parameters<typeof discardSheetDraft>);
  }) as WorkflowRuntime["discardSheetDraft"];

  const invokeApplyPreSaveState = ((...args: any[]) => {
        const applyPreSaveState = (
    checks: PreSaveChecks | null | undefined,
    status?: PreSaveStatus | null,
  ) => {
    const normalized = checks || {};
    setPreSaveChecks(normalized);
    setPreSaveStatus(status || {});
  };
    return applyPreSaveState(...args as Parameters<typeof applyPreSaveState>);
  }) as WorkflowRuntime["applyPreSaveState"];

  const invokeGenerateSheetFromSelectedOcr = ((...args: any[]) => {
    const { orderId, setSheetPayload, selectedOcrResultRef, invalidateSheetPreSaveChecks, markSheetJsonStale, runAction } = runtime;
    const generateSheetFromSelectedOcr = () =>
    runAction("Step3 sheet source", async ({ adopt }) => {
      const response = await apiClient.get<{
        order_id: string;
        selected_ocr_result_id: string;
        sheet?: Record<string, unknown>;
      }>(`/orders/${orderId}/workflow-v2/sheet-source`, {timeout: CANONICAL_SOURCE_READ_TIMEOUT_MS});
      adopt(() => {
        if (response.data.order_id !== orderId
          || response.data.selected_ocr_result_id !== selectedOcrResultRef.current) {
          throw new Error("注文または選択OCRが一致しないシートの応答は採用していません。");
        }
        const normalized = normalizeSheetPayload(response.data.sheet);
        if (!normalized) {
          throw new Error("選択OCRからシートを生成できませんでした");
        }
        pendingSheetCellEditsRef.current.clear();
        setSheetPayload(normalized);
        markSheetJsonStale();
        setSheetAutoEditResult(null);
        setLocalAnomalyReview(null);
        invalidateSheetPreSaveChecks();
        setSelectedAutoEditIndex(null);
        setSelectedAnomalyIndex(null);
      });
    }, {
      successMessage: "選択OCRからシートを生成しました",
      refreshAfter: false,
      replacesInput: true,
    });
    return generateSheetFromSelectedOcr(...args as Parameters<typeof generateSheetFromSelectedOcr>);
  }) as WorkflowRuntime["generateSheetFromSelectedOcr"];

  const invokeGetSheetPayloadForAction = ((...args: any[]) => {
    const { flushPendingSheetCellEdits } = runtime;
    const getSheetPayloadForAction = () => flushPendingSheetCellEdits();
    return getSheetPayloadForAction(...args as Parameters<typeof getSheetPayloadForAction>);
  }) as WorkflowRuntime["getSheetPayloadForAction"];

  const invokeRefreshSheetJsonForDetails = ((...args: any[]) => {
    const { setError, flushPendingSheetCellEdits } = runtime;
    const refreshSheetJsonForDetails = () => {
    const latestSheet = flushPendingSheetCellEdits();
    if (!latestSheet) {
      setError("現在のシート入力を確認できません。JSONは置き換えていません。");
      return;
    }
    setSheetJson(formatJson(latestSheet));
    setSheetJsonStale(false);
  };
    return refreshSheetJsonForDetails(...args as Parameters<typeof refreshSheetJsonForDetails>);
  }) as WorkflowRuntime["refreshSheetJsonForDetails"];

  const invokeFlushPendingSheetCellEdits = ((...args: any[]) => {
    const { setSheetPayload, markSheetJsonStale } = runtime;
    const flushPendingSheetCellEdits = () => {
    const edits = Array.from(pendingSheetCellEditsRef.current.values());
    const baseSheet = sheetPayloadRef.current;
    if (!edits.length) return baseSheet;
    if (!baseSheet) {
      throw new Error("編集中のシートの正本を確認できません。入力を保持して処理を停止しました。");
    }
    const rows = baseSheet.rows.map((row) => [...row]);
    for (const edit of edits) {
      if (!rows[edit.rowIndex] || edit.colIndex < 0 || edit.colIndex >= rows[edit.rowIndex].length) {
        throw new Error("編集中のセル位置を確認できません。入力を保持して処理を停止しました。");
      }
      rows[edit.rowIndex][edit.colIndex] = edit.value;
    }
    const edited = new Set(edits.map(edit => `${edit.rowIndex}:${edit.colIndex}`));
    const nextSheet = { ...baseSheet, rows, ...(quantityReview(baseSheet).length ? {
      quantity_ocr_review: quantityReview(baseSheet).map(item => edited.has(`${item.row_index}:${item.col_index}`)
        ? {...item, confirmed_blank:false} : item),
    } : {}) };
    pendingSheetCellEditsRef.current.clear();
    const cleanSheet = editableQuantities(nextSheet);
    setSheetPayload(cleanSheet);
    markSheetJsonStale();
    return cleanSheet;
  };
    return flushPendingSheetCellEdits(...args as Parameters<typeof flushPendingSheetCellEdits>);
  }) as WorkflowRuntime["flushPendingSheetCellEdits"];

  const invokeUpdateSheetCell = ((...args: any[]) => {
    const { unsavedSessionRef, quadAuth, workingInputGenerationRef, markSheetDirty, anomalyReview, anomalyWarnings } = runtime;
    const updateSheetCell = (rowIndex: number, colIndex: number, value: string) => {
    unsavedSessionRef.current = quadAuth();
    ++workingInputGenerationRef.current;
    markSheetDirty();
    setLocalAnomalyReview((current) => {
      const sourceReview = current || anomalyReview;
      if (!sourceReview) return current;
      const warnings = removeItemsForSheetCell(anomalyWarnings, rowIndex, colIndex);
      return { ...sourceReview, warnings };
    });
    setSheetAutoEditResult((current) => {
      if (!current) return current;
      return { ...current, patches: removeItemsForSheetCell(current.patches || [], rowIndex, colIndex) };
    });
    if (selectedAutoEditIndex !== null) setSelectedAutoEditIndex(null);
    if (selectedAnomalyIndex !== null) setSelectedAnomalyIndex(null);
    pendingSheetCellEditsRef.current.set(`${rowIndex}:${colIndex}`, { rowIndex, colIndex, value });
  };
    return updateSheetCell(...args as Parameters<typeof updateSheetCell>);
  }) as WorkflowRuntime["updateSheetCell"];

  const invokeFocusSheetInput = ((...args: any[]) => {
        const focusSheetInput = (rowIndex: number, colIndex: number) => {
    requestAnimationFrame(() => {
      const selector = `[data-sheet-row="${rowIndex}"][data-sheet-col="${colIndex}"]`;
      const nextInput = document.querySelector<HTMLInputElement>(selector);
      nextInput?.focus();
      nextInput?.select();
    });
  };
    return focusSheetInput(...args as Parameters<typeof focusSheetInput>);
  }) as WorkflowRuntime["focusSheetInput"];

  const invokeConfirmQuantityBlank = ((...args: any[]) => {
    const { setSheetPayload, unsavedSessionRef, quadAuth, workingInputGenerationRef, invalidateSheetPreSaveChecks, markSheetDirty, markSheetJsonStale, flushPendingSheetCellEdits } = runtime;
    const confirmQuantityBlank = (rowIndex: number, colIndex: number) => {
    const current = flushPendingSheetCellEdits();
    if (!current || String(current.rows[rowIndex]?.[colIndex] || '').trim()) return;
    unsavedSessionRef.current = quadAuth();
    ++workingInputGenerationRef.current;
    setSheetPayload({...current, quantity_ocr_review: quantityReview(current).map(item =>
      item.row_index === rowIndex && item.col_index === colIndex ? {...item, confirmed_blank:true} : item)});
    markSheetDirty(); markSheetJsonStale(); invalidateSheetPreSaveChecks();
    setLocalAnomalyReview(null);
  };
    return confirmQuantityBlank(...args as Parameters<typeof confirmQuantityBlank>);
  }) as WorkflowRuntime["confirmQuantityBlank"];

  const invokeHandleSheetInputKeyDown = ((...args: any[]) => {
    const { focusSheetInput } = runtime;
    const handleSheetInputKeyDown = (event: KeyboardEvent<HTMLInputElement>, rowIndex: number, colIndex: number) => {
    if (event.key !== "Enter" || event.nativeEvent.isComposing) return;
    event.preventDefault();
    const nextRowIndex = rowIndex + 1;
    if (!sheetPayload?.rows[nextRowIndex]) return;
    focusSheetInput(nextRowIndex, colIndex);
  };
    return handleSheetInputKeyDown(...args as Parameters<typeof handleSheetInputKeyDown>);
  }) as WorkflowRuntime["handleSheetInputKeyDown"];

  const invokeSelectAnomalyWarning = ((...args: any[]) => {
    const { focusSheetInput } = runtime;
    const selectAnomalyWarning = (warning: SheetAnomalyWarning, index: number) => {
    setSelectedAnomalyIndex(index);
    setSelectedAutoEditIndex(null);
    if (typeof warning.row_index === "number" && typeof warning.col_index === "number") {
      setFocusedSheetCell({ rowIndex: warning.row_index, colIndex: warning.col_index });
      focusSheetInput(warning.row_index, warning.col_index);
    }
  };
    return selectAnomalyWarning(...args as Parameters<typeof selectAnomalyWarning>);
  }) as WorkflowRuntime["selectAnomalyWarning"];

  const invokeSelectAutoEditPatch = ((...args: any[]) => {
    const { focusSheetInput } = runtime;
    const selectAutoEditPatch = (patch: SheetAutoEditPatch, index: number) => {
    setSelectedAutoEditIndex(index);
    setSelectedAnomalyIndex(null);
    if (typeof patch.row_index === "number" && typeof patch.col_index === "number") {
      setFocusedSheetCell({ rowIndex: patch.row_index, colIndex: patch.col_index });
      focusSheetInput(patch.row_index, patch.col_index);
    }
  };
    return selectAutoEditPatch(...args as Parameters<typeof selectAutoEditPatch>);
  }) as WorkflowRuntime["selectAutoEditPatch"];

  const invokeFillQuantityColumn = ((...args: any[]) => {
    const { setSheetPayload, workingInputGenerationRef, markSheetJsonStale, flushPendingSheetCellEdits } = runtime;
    const fillQuantityColumn = () => {
    flushPendingSheetCellEdits();
    const colIndex = Number(columnFillTarget);
    if (!sheetPayload || !Number.isInteger(colIndex) || colIndex < 0) return;
    ++workingInputGenerationRef.current;
    setLocalAnomalyReview(null);
    setSelectedAutoEditIndex(null);
    setSelectedAnomalyIndex(null);
    setSheetPayload((current) => {
      if (!current) return current;
      const rows = current.rows.map((row) => row.map((cell, idx) => (idx === colIndex ? columnFillValue : cell)));
      const nextSheet = { ...current, rows };
      markSheetJsonStale();
      return nextSheet;
    });
  };
    return fillQuantityColumn(...args as Parameters<typeof fillQuantityColumn>);
  }) as WorkflowRuntime["fillQuantityColumn"];

  const invokeSwapQuantityColumns = ((...args: any[]) => {
    const { setSheetPayload, workingInputGenerationRef, markSheetJsonStale, flushPendingSheetCellEdits } = runtime;
    const swapQuantityColumns = () => {
    flushPendingSheetCellEdits();
    const left = Number(swapLeftColumn);
    const right = Number(swapRightColumn);
    if (!sheetPayload || !Number.isInteger(left) || !Number.isInteger(right) || left === right) return;
    ++workingInputGenerationRef.current;
    setLocalAnomalyReview(null);
    setSelectedAutoEditIndex(null);
    setSelectedAnomalyIndex(null);
    setSheetPayload((current) => {
      if (!current) return current;
      const rows = current.rows.map((row) => {
        const next = [...row];
        const temp = next[left] || "";
        next[left] = next[right] || "";
        next[right] = temp;
        return next;
      });
      const nextSheet = { ...current, rows };
      markSheetJsonStale();
      return nextSheet;
    });
  };
    return swapQuantityColumns(...args as Parameters<typeof swapQuantityColumns>);
  }) as WorkflowRuntime["swapQuantityColumns"];

  const invokeApplyVisibleOcrSuggestions = ((...args: any[]) => {
    const { setSheetPayload, workingInputGenerationRef, markSheetJsonStale, ocrOverlayItemMap, flushPendingSheetCellEdits } = runtime;
    const applyVisibleOcrSuggestions = () => {
    flushPendingSheetCellEdits();
    if (!sheetPayload || !ocrOverlayItemMap.size) return;
    ++workingInputGenerationRef.current;
    setLocalAnomalyReview(null);
    setSelectedAutoEditIndex(null);
    setSelectedAnomalyIndex(null);
    setSheetPayload((current) => {
      if (!current) return current;
      const rows = current.rows.map((row, rowIdx) =>
        row.map((cell, colIdx) => {
          if (String(cell || "").trim()) return cell;
          const item = ocrOverlayItemMap.get(`${rowIdx}:${colIdx}`);
          const value = String(item?.value || "").trim();
          return value || cell;
        }),
      );
      const nextSheet = { ...current, rows };
      markSheetJsonStale();
      return nextSheet;
    });
  };
    return applyVisibleOcrSuggestions(...args as Parameters<typeof applyVisibleOcrSuggestions>);
  }) as WorkflowRuntime["applyVisibleOcrSuggestions"];

  const invokeReadOwnedSheetJob = ((...args: any[]) => {
    const { orderId } = runtime;
    const readOwnedSheetJob = (expected: OwnedSheetJob) => apiClient.get<SheetJobRead>(
    `/orders/${expected.orderId}/workflow-v2/sheet/auto-edit/${expected.jobId}`,
    {timeout: CANONICAL_SOURCE_READ_TIMEOUT_MS},
  );
    return readOwnedSheetJob(...args as Parameters<typeof readOwnedSheetJob>);
  }) as WorkflowRuntime["readOwnedSheetJob"];

  const invokeAcceptSheetJobStatus = ((...args: any[]) => {
    const { orderId, setWorkflow, setMessage, error, setError, workflowRevisionRef, selectedOcrResultRef, retireOutput, editorVersion } = runtime;
    const acceptSheetJobStatus = (expected: OwnedSheetJob, data: SheetJobRead) => {
    const job = data.job;
    const base = expected.baseRevision;
    if (sheetAutoEditJobInputRef.current !== expected || !expected.ownsContext()
      || !job || job.job_id !== expected.jobId || job.order_id !== expected.orderId
      || expected.selectedOcrResultId !== selectedOcrResultRef.current
      || data.diagnostic?.error || !isPositiveWorkflowRevision(base)
      || job.workflow_completion_revision !== base) return "conflict";
    if (job.status !== "done" && job.status !== "failed") {
      return job.status === "running" ? "pending" : "conflict";
    }
    const revision = job.workflow_result_revision;
    const observed = workflowRevisionRef.current?.revision;
    const editor = editorVersion("sheet");
    if (!isPositiveWorkflowRevision(revision) || revision !== base + 1
      || (observed !== base && observed !== revision)
      || (editor.dirty && editor.baseRevision !== base && editor.baseRevision !== revision)) return "conflict";

    const sameInput = expected.isCurrent?.() === true
      && expected.sheetGeneration === sheetEditGenerationRef.current
      && expected.editorGeneration === editor.generation && (!editor.dirty || expected.baseRevision === editor.baseRevision);
    sheetAutoEditJobInputRef.current = null;
    if (editor.dirty) { editor.baseRevision = revision; editor.baseIsBootstrap = false; }
    if (observed !== revision) { retireOutput("download"); retireOutput("preview"); }
    workflowRevisionRef.current = {revision, bootstrap: false};
    setWorkflow(previous => previous?.order_id === expected.orderId
      && (previous.revision === base || previous.revision === revision)
      ? {...previous, revision} : previous);
    if (job.status === "done" && data.result && sameInput) {
      setSheetAutoEditResult({...data.result, job});
      setMessage("AI自動編集の候補を作成しました");
    } else {
      setSheetAutoEditResult({status: job.status === "failed" ? "failed" : "stopped",
        patches: [], job, llm: job.status === "failed" ? {status: "failed", error: job.error} : null});
      if (job.status === "failed") setError(job.error || "AI自動編集に失敗しました。入力は保持しています。");
      else setMessage("AI実行後に入力が変わったため、古い補正候補は表示しません。現在の入力で続けられます。");
    }
    setSelectedAutoEditIndex(null);
    return "settled";
  };
    return acceptSheetJobStatus(...args as Parameters<typeof acceptSheetJobStatus>);
  }) as WorkflowRuntime["acceptSheetJobStatus"];

  const invokeReadSheetConflict = ((...args: any[]) => {
    const { orderId, workflow, selectedOcrResultRef, capturePageOwner, ownsPageInput } = runtime;
    const readSheetConflict = async (current: () => boolean) => {
    const own = capturePageOwner();
    const params = new URLSearchParams({scope: "sheet"});
    if (own.context.documentId) params.set("selected_document_id", own.context.documentId);
    const latest = await apiClient.get<InspectionPayload>(`/orders/${orderId}/workflow-v2/display?${params}`,
      {timeout: CANONICAL_SOURCE_READ_TIMEOUT_MS}).then(response => response.data).catch(() => null);
    if (!current() || !ownsPageInput(own)) return;
    const remote = latest?.workflow;
    const localSheet = sheetPayloadRef.current;
    const rawSaved = latest?.saved_sheet?.sheet;
    const saved = rawSaved && Array.isArray(rawSaved.fields) && Array.isArray(rawSaved.rows)
      ? normalizeSheetPayload(rawSaved) : null;
    const details: string[] = [];
    if (!remote || remote.order_id !== own.context.orderId) {
      details.push("最新状態を取得できませんでした。編集中の入力はそのままです。");
    } else {
      if (remote.selected_ocr_result_id !== selectedOcrResultRef.current) details.push("採用されているOCRが変わっています。");
      if (remote.template_version_id !== workflow?.template_version_id) details.push("施設の帳票設定が変わっています。");
      if (remote.saved_sheet_id !== workflow?.saved_sheet_id) details.push("保存済みシートが更新されています。");
      if (saved && localSheet && sameRecordedValue(localSheet.fields, saved.fields)
        && localSheet.row_ids?.length === localSheet.rows.length && saved.rows.length === localSheet.rows.length
        && localSheet.row_ids.every(Boolean) && new Set(localSheet.row_ids).size === localSheet.rows.length
        && sameRecordedValue(localSheet.row_ids, saved.row_ids)) {
        let differenceCount = 0;
        localSheet.rows.forEach((row, r) => localSheet.fields.forEach((field, c) => {
          if (isLockedSheetField(field)) return;
          const input = pendingSheetCellEditsRef.current.get(`${r}:${c}`)?.value ?? row[c];
          const stored = saved.rows[r]?.[c];
          if (String(input ?? "") === String(stored ?? "")) return;
          differenceCount++;
          if (differenceCount <= 8) details.push(`${r + 1}行目 ${localSheet.header[c] || field}：編集中「${String(input ?? "") || "空欄"}」／最新保存「${String(stored ?? "") || "空欄"}」`);
        }));
        if (differenceCount > 8) details.push(`ほか ${differenceCount - 8} 件の差分があります。`);
      } else if (saved && localSheet) {
        details.push("行・列を同じセルとして照合できません。最新画面と原本を確認してください。");
      }
      if (!details.length) details.push("表示できる数量差分はありません。最新の注文状態を確認してから再開してください。");
    }
    setSheetConflict({orderId: own.context.orderId, documentId: own.context.documentId,
      revision: remote?.order_id === own.context.orderId ? remote.revision ?? null : null, details});
  };
    return readSheetConflict(...args as Parameters<typeof readSheetConflict>);
  }) as WorkflowRuntime["readSheetConflict"];

  const invokeSettleOwnedSheetJob = ((...args: any[]) => {
    const { readOwnedSheetJob, acceptSheetJobStatus, readSheetConflict } = runtime;
    const settleOwnedSheetJob = async (adopt: ActionAdoption, current = () => true) => {
    const expected = sheetAutoEditJobInputRef.current;
    if (!expected || !expected.ownsContext()) return;
    let data: SheetJobRead;
    try { data = (await readOwnedSheetJob(expected)).data; }
    catch { throw new Error("AI自動編集の状態を確認できません。入力は保持しており、操作は送信していません。"); }
    const status = adopt(() => acceptSheetJobStatus(expected, data));
    if (status === "pending") throw new Error("AI自動編集を実行中です。入力は保持しています。完了後にもう一度操作してください。");
    if (status === "conflict") {
      await readSheetConflict(current);
      throw new Error("AI自動編集と最新の注文状態が一致しません。入力を保持し、操作は送信していません。");
    }
  };
    return settleOwnedSheetJob(...args as Parameters<typeof settleOwnedSheetJob>);
  }) as WorkflowRuntime["settleOwnedSheetJob"];

  const invokePollSheetAutoEditJob = ((...args: any[]) => {
    const { busyActionRef, setError, readOwnedSheetJob, acceptSheetJobStatus } = runtime;
    const pollSheetAutoEditJob = (jobId: string, attempt = 0) => {
    const expected = sheetAutoEditJobInputRef.current;
    // Background polling owns candidate presentation only. An explicit sheet action
    // can still reconcile the job's revision after the operator edits the input.
    const current = () => expected && expected.jobId === jobId && expected.ownsContext()
      && expected.isCurrent?.() === true && sheetAutoEditJobInputRef.current === expected;
    if (!expected || !current()) return;
    if (sheetAutoEditPollRef.current !== null) window.clearTimeout(sheetAutoEditPollRef.current);
    sheetAutoEditPollRef.current = window.setTimeout(async () => {
      sheetAutoEditPollRef.current = null;
      if (!current()) return;
      if (busyActionRef.current) { pollSheetAutoEditJob(jobId, attempt + 1); return; }
      try {
        const {data} = await readOwnedSheetJob(expected);
        if (!current()) return;
        if (busyActionRef.current) { pollSheetAutoEditJob(jobId, attempt + 1); return; }
        const status = acceptSheetJobStatus(expected, data);
        if (status === "pending") pollSheetAutoEditJob(jobId, attempt + 1);
        else if (status === "conflict") {
          sheetAutoEditJobInputRef.current = null;
          setSheetAutoEditResult(previous => previous ? {...previous, status:"stopped", patches:[]} : previous);
          setError("AI自動編集と注文の最新状態が一致しません。編集中の入力は保持しています。");
        }
      } catch {
        if (!current()) return;
        if (attempt < 3) pollSheetAutoEditJob(jobId, attempt + 1);
        else {
          setSheetAutoEditResult(previous => previous ? {...previous, status: "failed", patches: []} : previous);
          setError("AI自動編集の状態を取得できません。編集中の入力は保持しています。");
        }
      }
    }, attempt === 0 ? 1200 : 3000);
  };
    return pollSheetAutoEditJob(...args as Parameters<typeof pollSheetAutoEditJob>);
  }) as WorkflowRuntime["pollSheetAutoEditJob"];

  const invokeProposeSheetAutoEdit = ((...args: any[]) => {
    const { orderId, activeOrderIdRef, workflow, ownsPageContext, editorVersion, executeSheetValidation, runAction, getSheetPayloadForAction, pollSheetAutoEditJob } = runtime;
    const proposeSheetAutoEdit = () =>
    runAction("Step3 AI auto edit", async ({ adopt, captureContinuation }) => {
      const parsed = adopt(() => getSheetPayloadForAction());
      if (!parsed) {
        throw new Error("AI自動編集に渡せるシートがありません");
      }
      const response = await executeSheetValidation((config) => apiClient.post<{
        job?: SheetAutoEditResult["job"];
        workflow?: WorkflowV2;
      }>(
        `/orders/${orderId}/workflow-v2/sheet/auto-edit`,
        {
          sheet: parsed,
          use_llm: true,
        },
        config,
      ), (captured, started) => {
        const jobId = String(started.data.job?.job_id || "").trim();
        const sheetEditor = editorVersion("sheet");
        if (!jobId || captured.orderId !== activeOrderIdRef.current || captured.editorGeneration !== sheetEditor.generation || sheetEditor.baseRevision === null) {
          throw new Error("AI自動編集 job の基準版を確定できません。再読込してから操作してください。");
        }
        sheetAutoEditJobInputRef.current = {
          jobId,
          orderId: captured.orderId,
          sheetGeneration: captured.editGeneration,
          editorGeneration: sheetEditor.generation,
          baseRevision: sheetEditor.baseRevision,
          isCurrent: null,
          ownsContext: () => ownsPageContext(captured.owner),
          selectedOcrResultId: started.data.workflow?.selected_ocr_result_id,
        };
      }, adopt);
      adopt(() => {
        const job = response.data.job || null;
        const started = sheetAutoEditJobInputRef.current;
        if (!started || started.jobId !== job?.job_id) {
          throw new Error("AI自動編集 job の開始応答が一致しません。再読込してから操作してください。");
        }
        sheetAutoEditJobInputRef.current = {
          ...started,
          isCurrent: captureContinuation(),
        };
        setSheetAutoEditResult({
          status: "running",
          patches: [],
          llm: { status: "running" },
          job,
        });
        setSelectedAutoEditIndex(null);
        if (job?.job_id) {
          pollSheetAutoEditJob(job.job_id);
        }
      });
    }, {
      successMessage: "AI自動編集を開始しました",
      refreshAfter: false,
    });
    return proposeSheetAutoEdit(...args as Parameters<typeof proposeSheetAutoEdit>);
  }) as WorkflowRuntime["proposeSheetAutoEdit"];

  const invokeApplySheetAutoEditPatches = ((...args: any[]) => {
    const { setSheetPayload, workingInputGenerationRef, markSheetJsonStale, autoEditPatches, flushPendingSheetCellEdits } = runtime;
    const applySheetAutoEditPatches = () => {
    flushPendingSheetCellEdits();
    const patches = autoEditPatches;
    if (!sheetPayload || !patches.length) return;
    ++workingInputGenerationRef.current;
    setLocalAnomalyReview(null);
    setSelectedAnomalyIndex(null);
    setSelectedAutoEditIndex(null);
    setSheetPayload((current) => {
      if (!current) return current;
      const rows = current.rows.map((row) => [...row]);
      for (const patch of patches) {
        if (!rows[patch.row_index] || patch.col_index < 0 || patch.col_index >= rows[patch.row_index].length) continue;
        rows[patch.row_index][patch.col_index] = String(patch.suggested_value || "").trim();
      }
      const nextSheet = { ...current, rows };
      markSheetJsonStale();
      return nextSheet;
    });
    setSheetAutoEditResult(null);
  };
    return applySheetAutoEditPatches(...args as Parameters<typeof applySheetAutoEditPatches>);
  }) as WorkflowRuntime["applySheetAutoEditPatches"];

  const invokeApplySingleSheetAutoEditPatch = ((...args: any[]) => {
    const { setSheetPayload, workingInputGenerationRef, markSheetJsonStale, anomalyReview, anomalyWarnings, flushPendingSheetCellEdits } = runtime;
    const applySingleSheetAutoEditPatch = (patch: SheetAutoEditPatch) => {
    flushPendingSheetCellEdits();
    if (!sheetPayload || typeof patch.row_index !== "number" || typeof patch.col_index !== "number") return;
    const suggestedValue = String(patch.suggested_value || "").trim();
    if (!suggestedValue) return;
    ++workingInputGenerationRef.current;
    setLocalAnomalyReview((current) => {
      const sourceReview = current || anomalyReview;
      if (!sourceReview) return current;
      return {
        ...sourceReview,
        warnings: removeItemsForSheetCell(anomalyWarnings, patch.row_index, patch.col_index),
      };
    });
    setSelectedAnomalyIndex(null);
    setSheetPayload((current) => {
      if (!current) return current;
      const rows = current.rows.map((row) => [...row]);
      if (!rows[patch.row_index] || patch.col_index < 0 || patch.col_index >= rows[patch.row_index].length) return current;
      rows[patch.row_index][patch.col_index] = suggestedValue;
      const nextSheet = { ...current, rows };
      markSheetJsonStale();
      return nextSheet;
    });
    setSheetAutoEditResult((current) => {
      if (!current) return current;
      return {
        ...current,
        patches: removeFirstMatchingItem(current.patches || [], (item) => sameSheetPatchTarget(item, patch)),
      };
    });
    setSelectedAutoEditIndex(null);
  };
    return applySingleSheetAutoEditPatch(...args as Parameters<typeof applySingleSheetAutoEditPatch>);
  }) as WorkflowRuntime["applySingleSheetAutoEditPatch"];

  const invokeDismissSingleSheetAutoEditPatch = ((...args: any[]) => {
        const dismissSingleSheetAutoEditPatch = (patch: SheetAutoEditPatch) => {
    setSheetAutoEditResult((current) => {
      if (!current) return current;
      return {
        ...current,
        patches: removeFirstMatchingItem(current.patches || [], (item) => sameSheetPatchTarget(item, patch)),
      };
    });
    setSelectedAutoEditIndex(null);
  };
    return dismissSingleSheetAutoEditPatch(...args as Parameters<typeof dismissSingleSheetAutoEditPatch>);
  }) as WorkflowRuntime["dismissSingleSheetAutoEditPatch"];

  const invokeApplyAnomalyCorrections = ((...args: any[]) => {
    const { setSheetPayload, workingInputGenerationRef, markSheetJsonStale, anomalyWarnings, flushPendingSheetCellEdits } = runtime;
    const applyAnomalyCorrections = () => {
    flushPendingSheetCellEdits();
    const patches = anomalyWarnings.filter((warning) => (
      typeof warning.row_index === "number"
      && typeof warning.col_index === "number"
      && String(warning.suggested_value || "").trim()
    ));
    if (!sheetPayload || !patches.length) return;
    ++workingInputGenerationRef.current;
    setSheetPayload((current) => {
      if (!current) return current;
      const rows = current.rows.map((row) => [...row]);
      for (const warning of patches) {
        const rowIndex = Number(warning.row_index);
        const colIndex = Number(warning.col_index);
        if (!rows[rowIndex] || colIndex < 0 || colIndex >= rows[rowIndex].length) continue;
        rows[rowIndex][colIndex] = String(warning.suggested_value || "").trim();
      }
      const nextSheet = { ...current, rows };
      markSheetJsonStale();
      return nextSheet;
    });
    setSelectedAnomalyIndex(null);
    setSelectedAutoEditIndex(null);
  };
    return applyAnomalyCorrections(...args as Parameters<typeof applyAnomalyCorrections>);
  }) as WorkflowRuntime["applyAnomalyCorrections"];

  const invokeApplySingleAnomalyCorrection = ((...args: any[]) => {
    const { setSheetPayload, workingInputGenerationRef, markSheetJsonStale, anomalyReview, anomalyWarnings, flushPendingSheetCellEdits } = runtime;
    const applySingleAnomalyCorrection = (warning: SheetAnomalyWarning) => {
    flushPendingSheetCellEdits();
    if (!sheetPayload || typeof warning.row_index !== "number" || typeof warning.col_index !== "number") return;
    const suggestedValue = String(warning.suggested_value || "").trim();
    if (!suggestedValue) return;
    ++workingInputGenerationRef.current;
    const rowIndex = Number(warning.row_index);
    const colIndex = Number(warning.col_index);
    setSheetPayload((current) => {
      if (!current) return current;
      const rows = current.rows.map((row) => [...row]);
      if (!rows[rowIndex] || colIndex < 0 || colIndex >= rows[rowIndex].length) return current;
      rows[rowIndex][colIndex] = suggestedValue;
      const nextSheet = { ...current, rows };
      markSheetJsonStale();
      return nextSheet;
    });
    const sourceReview = anomalyReview || {};
    setLocalAnomalyReview({
      ...sourceReview,
      warnings: removeFirstMatchingItem(anomalyWarnings, (item) => sameSheetPatchTarget(item, warning)),
    });
    setSheetAutoEditResult((current) => {
      if (!current) return current;
      return { ...current, patches: removeItemsForSheetCell(current.patches || [], rowIndex, colIndex) };
    });
    setSelectedAnomalyIndex(null);
    setSelectedAutoEditIndex(null);
  };
    return applySingleAnomalyCorrection(...args as Parameters<typeof applySingleAnomalyCorrection>);
  }) as WorkflowRuntime["applySingleAnomalyCorrection"];

  const invokeDismissSingleAnomalyWarning = ((...args: any[]) => {
    const { orderId, setInspection, executeSheetValidation, applyPreSaveState, anomalyReview, runAction, getSheetPayloadForAction } = runtime;
    const dismissSingleAnomalyWarning = (warning: SheetAnomalyWarning) =>
    runAction("Step3 anomaly warning dismiss", async ({ adopt }) => {
      const parsed = adopt(() => getSheetPayloadForAction());
      if (!parsed) {
        throw new Error("異常候補の却下に使えるシートがありません");
      }
      const response = await executeSheetValidation((config) => apiClient.post<{ anomaly_review?: Record<string, unknown>; pre_save_checks?: PreSaveChecks; pre_save_status?: PreSaveStatus }>(
        `/orders/${orderId}/workflow-v2/sheet/anomaly-review/dismiss`,
        { sheet: parsed, warning },
        config,
      ), undefined, adopt);
      adopt(() => {
        const nextAnomalyReview = anomalyReviewWithoutWarning(response.data.anomaly_review || anomalyReview, warning);
        setLocalAnomalyReview(nextAnomalyReview);
        setInspection((current) => current ? { ...current, anomaly_review: nextAnomalyReview } : current);
        applyPreSaveState(response.data.pre_save_checks || {}, response.data.pre_save_status || null);
        setSelectedAnomalyIndex(null);
      });
    }, {
      successMessage: "異常候補を却下しました",
      refreshAfter: false,
    });
    return dismissSingleAnomalyWarning(...args as Parameters<typeof dismissSingleAnomalyWarning>);
  }) as WorkflowRuntime["dismissSingleAnomalyWarning"];

  const invokeSaveSheet = ((...args: any[]) => {
    const { orderId, workflow, setVisibleStep, workflowRevisionRef, selectedOcrResultRef, markSheetClean, executeSheetValidation, effectiveAnomalyReviewConfirmed, effectiveSheetReviewConfirmed, runAction, getSheetPayloadForAction, readSheetConflict } = runtime;
    const saveSheet = () =>
    runAction("Step3 sheet save", async ({ adopt, assertCurrent, current }) => {
      const latestWorkflow = await apiClient.get<WorkflowV2>(`/orders/${orderId}/workflow-v2`, {timeout: CANONICAL_SOURCE_READ_TIMEOUT_MS});
      assertCurrent();
      if (latestWorkflow.data.order_id !== orderId
        || latestWorkflow.data.selected_ocr_result_id !== selectedOcrResultRef.current
        || !sameRecordedValue(workflowRevisionTokenFromRead(latestWorkflow.data), workflowRevisionRef.current)) {
        await readSheetConflict(current);
        throw new Error("注文の状態が変わりました。入力は保持しています。下の差分を確認してください。");
      }
      if (!latestWorkflow.data?.selected_ocr_result_id) {
        setVisibleStep(2);
        throw new Error("正解OCRが未選択です。Step2で使用するOCR結果を一つ選んでから、シートを保存してください。");
      }
      const parsed = adopt(() => getSheetPayloadForAction());
      if (!parsed) {
        throw new Error("保存できるシートがありません");
      }
      const sheetEditGeneration = sheetEditGenerationRef.current;
      if (!effectiveAnomalyReviewConfirmed || !effectiveSheetReviewConfirmed) {
        throw new Error("シート保存前に、異常チェックとシート確認を完了してください。");
      }
      await executeSheetValidation((config) => apiClient.put<{ workflow?: WorkflowV2 }>(`/orders/${orderId}/workflow-v2/sheet`, {
        sheet: parsed,
        edited_by: "operator",
      }, config), () => {
        if (sheetEditGeneration !== sheetEditGenerationRef.current) {
          throw new Error("シート保存中に注文または入力が変更されました。再読込してから操作してください。");
        }
        markSheetClean();
        setSelectedAnomalyIndex(null);
        setSelectedAutoEditIndex(null);
      }, adopt);
    }, {
      successMessage: "シートを保存しました",
      nextStep: 4,
    });
    return saveSheet(...args as Parameters<typeof saveSheet>);
  }) as WorkflowRuntime["saveSheet"];

  const invokeRunAnomalyReview = ((...args: any[]) => {
    const { orderId, workflow, executeSheetValidation, applyPreSaveState, runAction, getSheetPayloadForAction } = runtime;
    const runAnomalyReview = () =>
    runAction("Step3 anomaly review", async ({ adopt }) => {
      const parsed = adopt(() => getSheetPayloadForAction());
      if (!parsed) {
        throw new Error("数量異常チェックに渡せるシートがありません");
      }
      const response = await executeSheetValidation((config) => apiClient.post<{ workflow?: WorkflowV2; anomaly_review?: Record<string, unknown>; pre_save_checks?: PreSaveChecks; pre_save_status?: PreSaveStatus }>(
        `/orders/${orderId}/workflow-v2/sheet/anomaly-review`,
        { sheet: parsed, use_llm: true },
        { ...config, timeout: AI_REVIEW_REQUEST_TIMEOUT_MS },
      ), undefined, adopt);
      adopt(() => {
        setLocalAnomalyReview(response.data.anomaly_review || null);
        applyPreSaveState(response.data.pre_save_checks || {}, response.data.pre_save_status || null);
        setSelectedAnomalyIndex(null);
        setSelectedAutoEditIndex(null);
      });
    }, {
      successMessage: "数量異常チェックを実行しました",
      refreshAfter: false,
    });
    return runAnomalyReview(...args as Parameters<typeof runAnomalyReview>);
  }) as WorkflowRuntime["runAnomalyReview"];

  const invokeShowSheetReview = ((...args: any[]) => {
    const { orderId, workflow, executeSheetValidation, applyPreSaveState, runAction, getSheetPayloadForAction } = runtime;
    const showSheetReview = () =>
    runAction("Step3 sheet review confirm", async ({ adopt }) => {
      const parsed = adopt(() => getSheetPayloadForAction());
      if (!parsed) {
        throw new Error("シート確認に使えるシートがありません");
      }
      const response = await executeSheetValidation((config) => apiClient.post<{ workflow?: WorkflowV2; pre_save_checks?: PreSaveChecks; pre_save_status?: PreSaveStatus }>(
        `/orders/${orderId}/workflow-v2/sheet/review-confirm`,
        { sheet: parsed },
        config,
      ), undefined, adopt);
      adopt(() => {
        applyPreSaveState(response.data.pre_save_checks || {}, response.data.pre_save_status || null);
        setOcrPreviewMode("sheet");
      });
    }, {
      successMessage: "シート確認を記録しました",
      refreshAfter: false,
    });
    return showSheetReview(...args as Parameters<typeof showSheetReview>);
  }) as WorkflowRuntime["showSheetReview"];

  return { sheetJson, setSheetJson, sheetJsonStale, setSheetJsonStale, sheetPayload, setSheetPayloadState, sheetConflict, setSheetConflict, quantityOutputBlocked, setQuantityOutputBlocked, quantityJumpRef, step3LayoutMode, setStep3LayoutMode, ocrPreviewMode, setOcrPreviewMode, preSaveChecks, setPreSaveChecks, preSaveStatus, setPreSaveStatus, focusedSheetCell, setFocusedSheetCell, sheetPayloadRef, pendingSheetCellEditsRef, sheetDirtyRef, sheetEditGenerationRef, sheetDirty, setSheetDirty, ocrConfidenceDisplayMode, setOcrConfidenceDisplayMode, sheetAutoEditResult, setSheetAutoEditResult, localAnomalyReview, setLocalAnomalyReview, selectedAutoEditIndex, setSelectedAutoEditIndex, selectedAnomalyIndex, setSelectedAnomalyIndex, columnFillTarget, setColumnFillTarget, columnFillValue, setColumnFillValue, swapLeftColumn, setSwapLeftColumn, swapRightColumn, setSwapRightColumn, overlayImageSize, setOverlayImageSize, overlayImageRef, sheetAutoEditPollRef, sheetAutoEditJobInputRef, setSheetPayload: invokeSetSheetPayload, invalidateSheetPreSaveChecks: invokeInvalidateSheetPreSaveChecks, markSheetDirty: invokeMarkSheetDirty, markSheetJsonStale: invokeMarkSheetJsonStale, markSheetClean: invokeMarkSheetClean, executeSheetValidation: invokeExecuteSheetValidation, discardSheetDraft: invokeDiscardSheetDraft, applyPreSaveState: invokeApplyPreSaveState, generateSheetFromSelectedOcr: invokeGenerateSheetFromSelectedOcr, getSheetPayloadForAction: invokeGetSheetPayloadForAction, refreshSheetJsonForDetails: invokeRefreshSheetJsonForDetails, flushPendingSheetCellEdits: invokeFlushPendingSheetCellEdits, updateSheetCell: invokeUpdateSheetCell, focusSheetInput: invokeFocusSheetInput, confirmQuantityBlank: invokeConfirmQuantityBlank, handleSheetInputKeyDown: invokeHandleSheetInputKeyDown, selectAnomalyWarning: invokeSelectAnomalyWarning, selectAutoEditPatch: invokeSelectAutoEditPatch, fillQuantityColumn: invokeFillQuantityColumn, swapQuantityColumns: invokeSwapQuantityColumns, applyVisibleOcrSuggestions: invokeApplyVisibleOcrSuggestions, readOwnedSheetJob: invokeReadOwnedSheetJob, acceptSheetJobStatus: invokeAcceptSheetJobStatus, readSheetConflict: invokeReadSheetConflict, settleOwnedSheetJob: invokeSettleOwnedSheetJob, pollSheetAutoEditJob: invokePollSheetAutoEditJob, proposeSheetAutoEdit: invokeProposeSheetAutoEdit, applySheetAutoEditPatches: invokeApplySheetAutoEditPatches, applySingleSheetAutoEditPatch: invokeApplySingleSheetAutoEditPatch, dismissSingleSheetAutoEditPatch: invokeDismissSingleSheetAutoEditPatch, applyAnomalyCorrections: invokeApplyAnomalyCorrections, applySingleAnomalyCorrection: invokeApplySingleAnomalyCorrection, dismissSingleAnomalyWarning: invokeDismissSingleAnomalyWarning, saveSheet: invokeSaveSheet, runAnomalyReview: invokeRunAnomalyReview, showSheetReview: invokeShowSheetReview };
}
