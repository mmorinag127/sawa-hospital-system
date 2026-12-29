import { type KeyboardEvent, type MouseEvent, useEffect, useMemo, useRef, useState } from "react";
import { emptyContext, defaultSheet, DEFAULT_HEADER_AXIS_REQUEST_TIMEOUT_MS, WORKFLOW_READ_PENDING_MESSAGE, CANONICAL_SOURCE_READ_TIMEOUT_MS, MAX_HEADER_AXIS_REQUEST_TIMEOUT_MS, MIN_HEADER_AXIS_REQUEST_TIMEOUT_MS, baseStepLabels, HAKODATE_REVIEW_CANVAS, AI_REVIEW_REQUEST_TIMEOUT_MS, recognitionReviewReason } from "../constants";
import type { WorkflowV2, OrderVersion, OrderDetail, PreSaveChecks, PreSaveStatus, QuadReviewPayload, HeaderAxisReviewPayload, RecognitionReviewPayload, RowAxisReviewPayload, FacilitySuggestionCandidate, ContextSuggestion, OcrResult, InspectionPayload, SheetPayload, OcrNumericCellItem, SheetAutoEditPatch, SheetAutoEditResult, SheetAnomalyWarning, TargetCellMapItem, OverlayBox, ConfidenceDisplayMode, Step3LayoutMode, OcrPreviewMode, OcrRunMode, OutputPreviewType, OutputPreview, LlmPromptPreset, FacilityOption, FacilityTemplateStatus, ExpandedCellCopyMode, FacilityTemplateColumn, WeekOption, WorkflowRevisionToken } from "../../../features/orders/workflowTypes";
import { formatJson, weekValueFromRange, weekRangeFromValue, describeWorkflowBlocker, stateLabel, formatFacilityLabel, contextSuggestionWeekValue, normalizeExpandedCellCopyMode, formatApiError } from "../helpers/formatting";
import { resolveCanonicalFacility, canonicalFacilityResolutionMessage, isPositiveWorkflowRevision, sameRecordedValue, sameQuadOverrideSource, workflowRevisionTokenFromRead } from "../../../features/orders/workflowContracts";
import { facilityReadSelection, facilityReadConfig } from "../../../services/orderFacilityRead";
import { apiClient, hasActiveSessionAuthHeader } from "../../../services/apiClient";
import { isQuantityRole, defaultHeaderForFacilityTemplateColumn, normalizeFacilityTemplateColumns, normalizeDietTypeToken, normalizeFacilityAreaToken, defaultNameForFacilityTemplateColumn, swapFacilityTemplateColumns, reindexFacilityTemplateColumns, createEmptyFacilityTemplateColumn, removeFacilityTemplateColumn, buildFacilityTemplateColumnsPayload } from "../helpers/facilityTemplate";
import {
  deriveWeekValueFromCalendarRange,
  formatWeekLabel,
  isConcreteWeekValue,
  normalizeConcreteWeekValue,
  normalizeWeekValue,
} from "../../../features/orders/orderDetailUtils";
import type { WorkflowRuntime } from "../runtime";

export function useWorkflowContext(runtime: WorkflowRuntime) {
const { error } = runtime;

  const [contextForm, setContextForm] = useState(emptyContext);
  const [weekDraft, setWeekDraft] = useState<string>("");
  const [weekOptions, setWeekOptions] = useState<WeekOption[]>([]);
  const [weekOptionsLoading, setWeekOptionsLoading] = useState<boolean>(false);
  const [weekOptionsError, setWeekOptionsError] = useState<string>("");
  const [facilityOptions, setFacilityOptions] = useState<FacilityOption[]>([]);
  const [facilityOptionsLoading, setFacilityOptionsLoading] = useState(false);
  const [facilityOptionsError, setFacilityOptionsError] = useState("");
  const [facilityTemplateStatus, setFacilityTemplateStatus] = useState<FacilityTemplateStatus>({
    facilityId: "",
    templateId: "",
    templateIds: [],
    facilityTemplateId: "",
    loading: false,
    error: "",
  });
  const [facilityResolvedConfig, setFacilityResolvedConfig] = useState<Record<string, any> | null>(null);
  const [facilityTemplateColumns, setFacilityTemplateColumns] = useState<FacilityTemplateColumn[]>([]);
  const [facilityTemplateColumnDraft, setFacilityTemplateColumnDraft] = useState<FacilityTemplateColumn[]>([]);
  const [facilityTemplateMessage, setFacilityTemplateMessage] = useState("");
  const [facilityTemplateSaving, setFacilityTemplateSaving] = useState(false);
  const [showFacilityTemplateEditor, setShowFacilityTemplateEditor] = useState(false);
  const [facilityTemplateSwapLeft, setFacilityTemplateSwapLeft] = useState("");
  const [facilityTemplateSwapRight, setFacilityTemplateSwapRight] = useState("");
  const [expandedCellCopyMode, setExpandedCellCopyMode] = useState<ExpandedCellCopyMode>("auto");
  const [expandedCellCopySaving, setExpandedCellCopySaving] = useState(false);
  const [showExceptionRange, setShowExceptionRange] = useState(false);
  const [customWeekRangeStart, setCustomWeekRangeStart] = useState<string>("");
  const [customWeekRangeEnd, setCustomWeekRangeEnd] = useState<string>("");
  const invokeApplyWeekValue = ((...args: any[]) => {
    const { beginWorkflowEditorEdit } = runtime;
    const applyWeekValue = (value: string) => {
    beginWorkflowEditorEdit("context");
    const range = weekRangeFromValue(value);
    setWeekDraft(value);
    setContextForm((current) => ({
      ...current,
      week_start: range.week_start,
      week_end: range.week_end,
    }));
  };
    return applyWeekValue(...args as Parameters<typeof applyWeekValue>);
  }) as WorkflowRuntime["applyWeekValue"];

  const invokeApplyCanonicalFacilityContext = ((...args: any[]) => {
    const { setMessage, setError, beginWorkflowEditorEdit } = runtime;
    const applyCanonicalFacilityContext = (facilityId: string) => {
    const resolution = resolveCanonicalFacility(
      facilityId,
      facilityOptions,
      facilityOptionsLoading,
      facilityOptionsError,
    );
    const canonicalFacility = resolution.option;
    if (resolution.status !== "ready" || !canonicalFacility) {
      setError(canonicalFacilityResolutionMessage(resolution));
      setMessage("");
      return false;
    }
    beginWorkflowEditorEdit("context");
    setContextForm((current) => ({ ...current, facility_id: canonicalFacility.id }));
    return true;
  };
    return applyCanonicalFacilityContext(...args as Parameters<typeof applyCanonicalFacilityContext>);
  }) as WorkflowRuntime["applyCanonicalFacilityContext"];

  const invokeApplyContextSuggestion = ((...args: any[]) => {
    const { setMessage, setError, beginWorkflowEditorEdit, contextSuggestion, applyCanonicalFacilityContext } = runtime;
    const applyContextSuggestion = () => {
    if (!contextSuggestion) return;
    const suggestedFacilityId = String(contextSuggestion.facility_id || "").trim();
    if (!applyCanonicalFacilityContext(suggestedFacilityId)) return;
    beginWorkflowEditorEdit("context");
    const weekValue = contextSuggestionWeekValue(contextSuggestion);
    const range = weekRangeFromValue(weekValue);
    setContextForm((current) => ({
      ...current,
      week_start: String(contextSuggestion.week_start || range.week_start || current.week_start || ""),
      week_end: String(contextSuggestion.week_end || range.week_end || current.week_end || ""),
    }));
    if (weekValue) {
      setWeekDraft(weekValue);
    }
    setMessage("PDFから推定した施設・週次候補をフォームに反映しました。Step1はまだ未確定です。");
    setError("");
  };
    return applyContextSuggestion(...args as Parameters<typeof applyContextSuggestion>);
  }) as WorkflowRuntime["applyContextSuggestion"];

  const invokeLoadFacilityTemplateStatus = ((...args: any[]) => {
    const { orderId, workflow, quadAliveRef, error, workflowRevisionRef, facilityReadGenerationRef, capturePageOwner, ownsPageInput, canAdoptReadEditorInput, effectiveWeekStart, effectiveWeekEnd, workflowContextConfirmed, facilityConfigReadKey, facilityConfigReadKeyRef, setFacilityConfigLoadedKey } = runtime;
    const loadFacilityTemplateStatus = async (facilityId: string, callerCurrent: () => boolean = () => true, acceptedWorkflow: WorkflowV2 | null = null) => {
    const own=capturePageOwner(), request=++facilityReadGenerationRef.current;
    const readWorkflow = acceptedWorkflow || workflow;
    const readKey = acceptedWorkflow ? JSON.stringify([orderId, contextForm.facility_id, effectiveWeekStart, effectiveWeekEnd,
      workflowContextConfirmed, acceptedWorkflow.facility_id, acceptedWorkflow.week_start, acceptedWorkflow.week_end,
      acceptedWorkflow.template_version_id, acceptedWorkflow.revision]) : facilityConfigReadKey;
    // React may not have rendered this operation's accepted revision yet.
    // Only the checked caller and its exact adopted revision may bridge that render.
    const current=()=>request===facilityReadGenerationRef.current
      && (readKey===facilityConfigReadKeyRef.current || (acceptedWorkflow !== null
        && facilityConfigReadKey===facilityConfigReadKeyRef.current
        && workflowRevisionRef.current.revision===acceptedWorkflow.revision))
      && ownsPageInput(own) && callerCurrent();
    if (!current()) return;
    const normalizedFacilityId = facilityId.trim();
    if (!normalizedFacilityId) {
      setFacilityTemplateStatus({
        facilityId: "",
        templateId: "",
        templateIds: [],
        facilityTemplateId: "",
        loading: false,
        error: "",
      });
      setFacilityResolvedConfig(null);
      setFacilityTemplateColumns([]);
      if (canAdoptReadEditorInput("templateColumns")) {
        setFacilityTemplateColumnDraft([]);
      }
      setFacilityTemplateMessage("");
      setFacilityTemplateSwapLeft("");
      setFacilityTemplateSwapRight("");
      return;
    }
    setFacilityTemplateStatus((current) => ({
      ...current,
      facilityId: normalizedFacilityId,
      loading: true,
      error: "",
    }));
    try {
      const selection = facilityReadSelection(orderId, normalizedFacilityId, effectiveWeekStart, effectiveWeekEnd, readWorkflow, workflowContextConfirmed);
      const res = await apiClient.get(selection.url);
      if (!current()) return;
      const resolved = facilityReadConfig(selection, res.data);
      const resolvedColumns = normalizeFacilityTemplateColumns(resolved?.fax_template?.columns);
      const templateId = String(resolved?.fax_template_id || "").trim();
      const templateIds = Array.isArray(resolved?.fax_template_ids)
        ? resolved.fax_template_ids.map((item: unknown) => String(item || "").trim()).filter(Boolean)
        : [];
      const facilityTemplateId = String(resolved?.facility_template_id || resolved?.facility_template_name || "").trim();
      setFacilityResolvedConfig(resolved);
      setFacilityConfigLoadedKey(readKey);
      setFacilityTemplateColumns(resolvedColumns);
      if (canAdoptReadEditorInput("templateColumns")) {
        setFacilityTemplateColumnDraft(resolvedColumns);
        setFacilityTemplateSwapLeft("");
        setFacilityTemplateSwapRight("");
      }
      setFacilityTemplateStatus({
        facilityId: normalizedFacilityId,
        templateId,
        templateIds,
        facilityTemplateId,
        loading: false,
        error: "",
      });
      return true;
    } catch (err: any) {
      if (!current()) return;
      setFacilityConfigLoadedKey("");
      setFacilityTemplateStatus({
        facilityId: normalizedFacilityId,
        templateId: "",
        templateIds: [],
        facilityTemplateId: "",
        loading: false,
        error: formatApiError(err, "施設テンプレート設定を取得できませんでした"),
      });
      setFacilityResolvedConfig(null);
      setFacilityTemplateColumns([]);
      if (canAdoptReadEditorInput("templateColumns")) {
        setFacilityTemplateColumnDraft([]);
        setFacilityTemplateSwapLeft("");
        setFacilityTemplateSwapRight("");
      }
    } finally {
      if (current() && quadAliveRef.current) {
        setFacilityTemplateStatus(status=>({...status,loading:false}));
      }
    }
  };
    return loadFacilityTemplateStatus(...args as Parameters<typeof loadFacilityTemplateStatus>);
  }) as WorkflowRuntime["loadFacilityTemplateStatus"];

  const invokeConfirmContext = ((...args: any[]) => {
    const { orderId, beginWorkflowEditorEdit, finishWorkflowEditorEdit, captureWorkflowInputVersion, workflowMutationConfig, adoptOwnWorkflowCommandResponse, retireReplacedWorkflowInput, selectedWeekValue, contextFacilityResolution, runAction } = runtime;
    const confirmContext = () =>
    runAction("Step1 context confirm", async ({ adopt }) => {
      if (contextFacilityResolution.status !== "ready") {
        throw new Error(canonicalFacilityResolutionMessage(contextFacilityResolution));
      }
      const fallbackRange = weekRangeFromValue(selectedWeekValue);
      const contextInputVersion = adopt(() => {
        beginWorkflowEditorEdit("context", true);
        return captureWorkflowInputVersion("context");
      });
      const response = await apiClient.post(`/orders/${orderId}/workflow-v2/context`, {
        facility_id: contextForm.facility_id,
        week_start: contextForm.week_start || fallbackRange.week_start,
        week_end: contextForm.week_end || fallbackRange.week_end,
      }, workflowMutationConfig(contextInputVersion));
      adopt(() => {
        if (!adoptOwnWorkflowCommandResponse(response.data, contextInputVersion)) {
          throw new Error("Step1設定の保存中に注文または入力が変更されました。再読込してから操作してください。");
        }
        retireReplacedWorkflowInput("context");
        finishWorkflowEditorEdit("context");
      });
    }, { replacesInput: true, preservedEditor: "context", successMessage: "施設と対象週を保存しました" });
    return confirmContext(...args as Parameters<typeof confirmContext>);
  }) as WorkflowRuntime["confirmContext"];

  const invokeUpdateFacilityTemplateColumn = ((...args: any[]) => {
    const { beginWorkflowEditorEdit } = runtime;
    const updateFacilityTemplateColumn = (
    rowIndex: number,
    key: keyof FacilityTemplateColumn,
    value: string,
  ) => {
    beginWorkflowEditorEdit("templateColumns");
    setFacilityTemplateColumnDraft((prev) =>
      prev.map((column, idx) => {
        if (idx !== rowIndex) return column;
        const next = { ...column, [key]: value };
        if (key === "role") {
          if (value === "quantity") {
            next.diet_type = normalizeDietTypeToken(next.diet_type || next.header || next.name || "") || "unknown";
            next.area_id = normalizeFacilityAreaToken(next.area_id || next.header || next.name || "");
          } else {
            next.diet_type = "";
            next.area_id = "";
            next.header_group = "";
          }
          next.header = defaultHeaderForFacilityTemplateColumn(next);
          next.name = defaultNameForFacilityTemplateColumn(next);
        }
        return next;
      }),
    );
  };
    return updateFacilityTemplateColumn(...args as Parameters<typeof updateFacilityTemplateColumn>);
  }) as WorkflowRuntime["updateFacilityTemplateColumn"];

  const invokeApplyFacilityTemplateColumnSwap = ((...args: any[]) => {
    const { beginWorkflowEditorEdit } = runtime;
    const applyFacilityTemplateColumnSwap = (leftIndex: number, rightIndex: number) => {
    beginWorkflowEditorEdit("templateColumns");
    setShowFacilityTemplateEditor(true);
    setFacilityTemplateColumnDraft((prev) => swapFacilityTemplateColumns(prev, leftIndex, rightIndex));
    setFacilityTemplateSwapLeft("");
    setFacilityTemplateSwapRight("");
    setFacilityTemplateMessage("施設区分列の並びを入れ替えました。保存するとこの施設のテンプレートに反映されます。");
  };
    return applyFacilityTemplateColumnSwap(...args as Parameters<typeof applyFacilityTemplateColumnSwap>);
  }) as WorkflowRuntime["applyFacilityTemplateColumnSwap"];

  const invokeApplySelectedFacilityTemplateColumnSwap = ((...args: any[]) => {
    const { applyFacilityTemplateColumnSwap } = runtime;
    const applySelectedFacilityTemplateColumnSwap = () => {
    const leftIndex = Number(facilityTemplateSwapLeft);
    const rightIndex = Number(facilityTemplateSwapRight);
    if (!Number.isInteger(leftIndex) || !Number.isInteger(rightIndex) || leftIndex === rightIndex) {
      setFacilityTemplateMessage("入れ替える2つの列を選択してください。");
      return;
    }
    applyFacilityTemplateColumnSwap(leftIndex, rightIndex);
  };
    return applySelectedFacilityTemplateColumnSwap(...args as Parameters<typeof applySelectedFacilityTemplateColumnSwap>);
  }) as WorkflowRuntime["applySelectedFacilityTemplateColumnSwap"];

  const invokeAppendFacilityTemplateColumn = ((...args: any[]) => {
    const { beginWorkflowEditorEdit } = runtime;
    const appendFacilityTemplateColumn = () => {
    beginWorkflowEditorEdit("templateColumns");
    setShowFacilityTemplateEditor(true);
    setFacilityTemplateColumnDraft((prev) => reindexFacilityTemplateColumns([...prev, createEmptyFacilityTemplateColumn(prev.length)]));
    setFacilityTemplateMessage("施設区分列を追加しました。保存するとこの施設のテンプレートに反映されます。");
  };
    return appendFacilityTemplateColumn(...args as Parameters<typeof appendFacilityTemplateColumn>);
  }) as WorkflowRuntime["appendFacilityTemplateColumn"];

  const invokeDeleteFacilityTemplateColumn = ((...args: any[]) => {
    const { beginWorkflowEditorEdit } = runtime;
    const deleteFacilityTemplateColumn = (rowIndex: number) => {
    beginWorkflowEditorEdit("templateColumns");
    setShowFacilityTemplateEditor(true);
    setFacilityTemplateColumnDraft((prev) => removeFacilityTemplateColumn(prev, rowIndex));
    setFacilityTemplateMessage("施設区分列を削除しました。保存するとこの施設のテンプレートに反映されます。");
  };
    return deleteFacilityTemplateColumn(...args as Parameters<typeof deleteFacilityTemplateColumn>);
  }) as WorkflowRuntime["deleteFacilityTemplateColumn"];

  const invokeSaveFacilityTemplateColumns = ((...args: any[]) => {
    const { orderId, workflow, setVisibleStep, busyGenerationRef, quadAliveRef, setError, pageOperationGenerationRef, facilitySaveGenerationRef, facilityReadGenerationRef, capturePageOwner, ownsPageInput, confirmWorkflowReplacement, createActionBoundary, executeWorkflowMutation, effectiveWeekStart, effectiveWeekEnd, contextFacilityResolution, facilitySaveReadOwnerRef, refreshAll, loadFacilityTemplateStatus } = runtime;
    const saveFacilityTemplateColumns = async () => {
    if (!confirmWorkflowReplacement("templateColumns")) return;
    const own=capturePageOwner(), operation=++facilitySaveGenerationRef.current;
    const pageOperation=++pageOperationGenerationRef.current;
    const busyOwner=busyGenerationRef.current;
    const operationCurrent=()=>operation===facilitySaveGenerationRef.current && pageOperation===pageOperationGenerationRef.current
      && busyOwner===busyGenerationRef.current && ownsPageInput(own);
    const { current, adopt } = createActionBoundary(operationCurrent, operationCurrent);
    if (!current()) { setFacilityTemplateMessage("注文・PDF・認証を確認してから保存してください。"); return; }
    if (contextFacilityResolution.status !== "ready") {
      setFacilityTemplateMessage(canonicalFacilityResolutionMessage(contextFacilityResolution));
      return;
    }
    const facilityId = contextForm.facility_id.trim();
    if (!facilityId || !orderId) {
      setFacilityTemplateMessage("施設を選択してください。");
      return;
    }
    if (!facilityTemplateColumnDraft.length) {
      setFacilityTemplateMessage("保存できる施設区分列がありません。");
      return;
    }
    setFacilityTemplateSaving(true);
    const saveReadOwner = current;
    facilitySaveReadOwnerRef.current = saveReadOwner;
    ++facilityReadGenerationRef.current;
    setFacilityTemplateMessage("施設区分列を保存中...");
    setError("");
    try {
      const columns = buildFacilityTemplateColumnsPayload(facilityTemplateColumnDraft);
      if (!current()) return;
      const response = await executeWorkflowMutation("templateColumns", (config) => apiClient.put(`/orders/${own.context.orderId}/workflow-v2/facility-template-columns`, { columns }, config), adopt);
      adopt(() => {
        const resolved = response.data?.resolved_config || null;
        const resolvedColumns = normalizeFacilityTemplateColumns(resolved?.fax_template?.columns ?? columns);
        setFacilityResolvedConfig(resolved);
        setFacilityTemplateColumns(resolvedColumns);
        setFacilityTemplateColumnDraft(resolvedColumns);
        setVisibleStep(1);
      });
      const refreshed = await refreshAll(current, null, adopt);
      if (!refreshed || !current()) return;
      const acceptedWorkflow = response.data?.workflow as WorkflowV2 | undefined;
      if (!acceptedWorkflow || acceptedWorkflow.order_id !== orderId
        || acceptedWorkflow.facility_id !== facilityId || acceptedWorkflow.week_start !== effectiveWeekStart
        || acceptedWorkflow.week_end !== effectiveWeekEnd || !acceptedWorkflow.template_version_id) {
        throw new Error("保存応答の注文・施設・週・版が一致しません。");
      }
      const templateLoaded = await loadFacilityTemplateStatus(facilityId,current,acceptedWorkflow);
      if (!templateLoaded || !current()) return;
      adopt(() => {
        setFacilityTemplateMessage(
          `施設区分列を保存しました。OCR結果を${Number(response.data?.ocr_results_cleared || 0)}件破棄したため、Step1からOCRを再実行してください。`,
        );
      });
    } catch (err: any) {
      if (current()) setFacilityTemplateMessage(formatApiError(err, "施設区分列の保存に失敗しました"));
    } finally {
      if (facilitySaveReadOwnerRef.current === saveReadOwner) facilitySaveReadOwnerRef.current = null;
      if (operation===facilitySaveGenerationRef.current && quadAliveRef.current) setFacilityTemplateSaving(false);
    }
  };
    return saveFacilityTemplateColumns(...args as Parameters<typeof saveFacilityTemplateColumns>);
  }) as WorkflowRuntime["saveFacilityTemplateColumns"];

  const invokeUpdateExpandedCellCopyMode = ((...args: any[]) => {
    const { orderId, setVisibleStep, busyGenerationRef, quadAliveRef, setMessage, setError, pageOperationGenerationRef, copySaveGenerationRef, capturePageOwner, ownsPageInput, createActionBoundary, executeWorkflowMutation, refreshAll, flushPendingSheetCellEdits } = runtime;
    const updateExpandedCellCopyMode = async (nextMode: ExpandedCellCopyMode) => {
    if (nextMode === expandedCellCopyMode) return;
    flushPendingSheetCellEdits();
    const own=capturePageOwner(), operation=++copySaveGenerationRef.current;
    const pageOperation=++pageOperationGenerationRef.current;
    const busyOwner=busyGenerationRef.current;
    const operationCurrent=()=>operation===copySaveGenerationRef.current && pageOperation===pageOperationGenerationRef.current
      && busyOwner===busyGenerationRef.current && ownsPageInput(own);
    const { current, adopt } = createActionBoundary(operationCurrent, operationCurrent);
    if (!current()) { setError("注文・PDF・認証を確認してから保存してください。"); return; }
    setExpandedCellCopySaving(true);
    setError("");
    setMessage("");
    try {
      if (!current()) return;
      const response = await executeWorkflowMutation("expandedCellCopy", (config) => apiClient.put(`/orders/${own.context.orderId}/workflow-v2/expanded-cell-copy-mode`, { mode: nextMode }, config), adopt);
      adopt(() => {
        setExpandedCellCopyMode(normalizeExpandedCellCopyMode(response.data?.expanded_cell_copy_mode));
      });
      await refreshAll(current, null, adopt);
      if (!current()) return;
      if (response.data?.selected_ocr_result_id) {
        setVisibleStep(3);
        setMessage("拡大セルコピー設定を変更しました。保存済みシートと編集中の値は保持されます。出力を再確認してください。");
      } else {
        setVisibleStep(1);
        setMessage("拡大セルコピー設定を変更しました。OCR実行前に設定を確認できます。");
      }
    } catch (err: any) {
      if (current()) setError(formatApiError(err, "拡大セルコピー設定の保存に失敗しました"));
    } finally {
      if (operation===copySaveGenerationRef.current && quadAliveRef.current) setExpandedCellCopySaving(false);
    }
  };
    return updateExpandedCellCopyMode(...args as Parameters<typeof updateExpandedCellCopyMode>);
  }) as WorkflowRuntime["updateExpandedCellCopyMode"];

  const invokeApplyCustomWeekRange = ((...args: any[]) => {
    const { setMessage, setError, applyWeekValue } = runtime;
    const applyCustomWeekRange = () => {
    const weekValue = deriveWeekValueFromCalendarRange(customWeekRangeStart, customWeekRangeEnd);
    if (!weekValue) {
      setError("例外範囲の日付が不正です。");
      return;
    }
    applyWeekValue(weekValue);
    setError("");
    setMessage("例外範囲を設定しました。");
  };
    return applyCustomWeekRange(...args as Parameters<typeof applyCustomWeekRange>);
  }) as WorkflowRuntime["applyCustomWeekRange"];

  return { contextForm, setContextForm, weekDraft, setWeekDraft, weekOptions, setWeekOptions, weekOptionsLoading, setWeekOptionsLoading, weekOptionsError, setWeekOptionsError, facilityOptions, setFacilityOptions, facilityOptionsLoading, setFacilityOptionsLoading, facilityOptionsError, setFacilityOptionsError, facilityTemplateStatus, setFacilityTemplateStatus, facilityResolvedConfig, setFacilityResolvedConfig, facilityTemplateColumns, setFacilityTemplateColumns, facilityTemplateColumnDraft, setFacilityTemplateColumnDraft, facilityTemplateMessage, setFacilityTemplateMessage, facilityTemplateSaving, setFacilityTemplateSaving, showFacilityTemplateEditor, setShowFacilityTemplateEditor, facilityTemplateSwapLeft, setFacilityTemplateSwapLeft, facilityTemplateSwapRight, setFacilityTemplateSwapRight, expandedCellCopyMode, setExpandedCellCopyMode, expandedCellCopySaving, setExpandedCellCopySaving, showExceptionRange, setShowExceptionRange, customWeekRangeStart, setCustomWeekRangeStart, customWeekRangeEnd, setCustomWeekRangeEnd, applyWeekValue: invokeApplyWeekValue, applyCanonicalFacilityContext: invokeApplyCanonicalFacilityContext, applyContextSuggestion: invokeApplyContextSuggestion, loadFacilityTemplateStatus: invokeLoadFacilityTemplateStatus, confirmContext: invokeConfirmContext, updateFacilityTemplateColumn: invokeUpdateFacilityTemplateColumn, applyFacilityTemplateColumnSwap: invokeApplyFacilityTemplateColumnSwap, applySelectedFacilityTemplateColumnSwap: invokeApplySelectedFacilityTemplateColumnSwap, appendFacilityTemplateColumn: invokeAppendFacilityTemplateColumn, deleteFacilityTemplateColumn: invokeDeleteFacilityTemplateColumn, saveFacilityTemplateColumns: invokeSaveFacilityTemplateColumns, updateExpandedCellCopyMode: invokeUpdateExpandedCellCopyMode, applyCustomWeekRange: invokeApplyCustomWeekRange };
}

export function useWorkflowContextSource5(runtime: WorkflowRuntime) {
  const facilitySaveGenerationRef = useRef(0), copySaveGenerationRef = useRef(0);
 return { facilitySaveGenerationRef, copySaveGenerationRef };
}

export function useWorkflowContextSource6(runtime: WorkflowRuntime) {
  const facilityReadGenerationRef = useRef(0);
 return { facilityReadGenerationRef };
}

export function useWorkflowContextSource17(runtime: WorkflowRuntime) {
 const { facilityConfigReadKey } = runtime;
 const facilityConfigReadKeyRef = useRef(facilityConfigReadKey);
 return { facilityConfigReadKeyRef };
}

export function useWorkflowContextSource18(runtime: WorkflowRuntime) {
  const facilitySaveReadOwnerRef = useRef<(() => boolean) | null>(null);
 return { facilitySaveReadOwnerRef };
}

export function useWorkflowContextEffect31(runtime: WorkflowRuntime) {
  const { contextForm, visibleStep, visibleStepReady, facilityConfigReadKey, facilitySaveReadOwnerRef, loadFacilityTemplateStatus } = runtime;
  useEffect(() => {
    if (facilitySaveReadOwnerRef.current?.()) return;
    if (!visibleStepReady || (visibleStep !== 3 && (visibleStep < 1 || visibleStep >= 2))) return;
    void loadFacilityTemplateStatus(contextForm.facility_id);
  }, [facilityConfigReadKey, visibleStep, visibleStepReady]);
}
