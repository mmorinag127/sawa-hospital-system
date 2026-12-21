import { type KeyboardEvent, type MouseEvent, useEffect, useMemo, useRef, useState } from "react";
import { resolveCanonicalFacility, canonicalFacilityResolutionMessage, isPositiveWorkflowRevision, sameRecordedValue, sameQuadOverrideSource, workflowRevisionTokenFromRead } from "../../../features/orders/workflowContracts";
import {
  deriveWeekValueFromCalendarRange,
  formatWeekLabel,
  isConcreteWeekValue,
  normalizeConcreteWeekValue,
  normalizeWeekValue,
} from "../../../features/orders/orderDetailUtils";
import { formatJson, weekValueFromRange, weekRangeFromValue, describeWorkflowBlocker, stateLabel, formatFacilityLabel, contextSuggestionWeekValue, stepIndexForState, normalizeExpandedCellCopyMode, formatApiError } from "../helpers/formatting";
import { nativeOcrOwner, type NativeOcrOwner } from "../../../features/orders/nativeOcrOwner";
import { emptyContext, defaultSheet, DEFAULT_HEADER_AXIS_REQUEST_TIMEOUT_MS, WORKFLOW_READ_PENDING_MESSAGE, CANONICAL_SOURCE_READ_TIMEOUT_MS, MAX_HEADER_AXIS_REQUEST_TIMEOUT_MS, MIN_HEADER_AXIS_REQUEST_TIMEOUT_MS, baseStepLabels, HAKODATE_REVIEW_CANVAS, AI_REVIEW_REQUEST_TIMEOUT_MS, recognitionReviewReason } from "../constants";
import { isQuantityRole, defaultHeaderForFacilityTemplateColumn, normalizeFacilityTemplateColumns, normalizeDietTypeToken, normalizeFacilityAreaToken, defaultNameForFacilityTemplateColumn, swapFacilityTemplateColumns, reindexFacilityTemplateColumns, createEmptyFacilityTemplateColumn, removeFacilityTemplateColumn, buildFacilityTemplateColumnsPayload } from "../helpers/facilityTemplate";
import { isLockedSheetField, classificationVisible, normalizeSheetPayload } from "../helpers/sheet";
import { normalizeDietLabel, formatWorkflowQuantity, formatWorkflowBagType, extractWorkflowBagRows, buildWorkflowBagSummaryRows, groupWorkflowBagRowsByDate, formatOutputPreviewCell } from "../../../features/orders/workflowBagView";
import { editableQuantities, isNumericQuantity, isQuantityField, pendingQuantities, quantityReview } from "../../../features/orders/sheetQuantities";
import type { WorkflowV2, OrderVersion, OrderDetail, PreSaveChecks, PreSaveStatus, QuadReviewPayload, HeaderAxisReviewPayload, RecognitionReviewPayload, RowAxisReviewPayload, FacilitySuggestionCandidate, ContextSuggestion, OcrResult, InspectionPayload, SheetPayload, OcrNumericCellItem, SheetAutoEditPatch, SheetAutoEditResult, SheetAnomalyWarning, TargetCellMapItem, OverlayBox, ConfidenceDisplayMode, Step3LayoutMode, OcrPreviewMode, OcrRunMode, OutputPreviewType, OutputPreview, LlmPromptPreset, FacilityOption, FacilityTemplateStatus, ExpandedCellCopyMode, FacilityTemplateColumn, WeekOption, WorkflowRevisionToken } from "../../../features/orders/workflowTypes";
import { unionOverlayBoxes } from "../helpers/overlay";
import { useWorkflowOwner, useWorkflowOwnerSource1, useWorkflowOwnerSource3, useWorkflowOwnerSource4, useWorkflowOwnerEffect14, useWorkflowOwnerSource16, useWorkflowOwnerSource2, useWorkflowOwnerSource12, useWorkflowOwnerSource13, useWorkflowOwnerSource10, useWorkflowOwnerSource11 } from "./useWorkflowOwner";
import { useWorkflowHistory } from "./useWorkflowHistory";
import { useWorkflowContext, useWorkflowContextSource5, useWorkflowContextSource6, useWorkflowContextSource17, useWorkflowContextSource18, useWorkflowContextEffect31 } from "./useWorkflowContext";
import { useGeometryReview } from "./useGeometryReview";
import { useRecognitionReview } from "./useRecognitionReview";
import { useWorkflowSheet } from "./useWorkflowSheet";
import { useWorkflowOutput, useWorkflowOutputSource7, useWorkflowOutputSource8, useWorkflowOutputEffect9 } from "./useWorkflowOutput";
import { useOrderWorkflow, useOrderWorkflowEffect15, useOrderWorkflowEffect19, useOrderWorkflowEffect20, useOrderWorkflowEffect21, useOrderWorkflowEffect22, useOrderWorkflowEffect23, useOrderWorkflowEffect24, useOrderWorkflowEffect25, useOrderWorkflowEffect26, useOrderWorkflowEffect27, useOrderWorkflowEffect28, useOrderWorkflowEffect29, useOrderWorkflowEffect30, useOrderWorkflowEffect32, useOrderWorkflowEffect33, useOrderWorkflowEffect34, useOrderWorkflowEffect35, useOrderWorkflowEffect36 } from "./useOrderWorkflow";
import type { WorkflowRuntime, ActionAdoption, OwnedSheetJob, SheetJobRead } from "../runtime";

export function useOrderWorkflowController() {
  const runtime = {} as WorkflowRuntime;
  Object.defineProperties(runtime, {
    router: { get: () => router },
    orderId: { get: () => orderId },
    activeOrderIdRef: { get: () => activeOrderIdRef },
    workflow: { get: () => workflow },
    setWorkflow: { get: () => setWorkflow },
    ocrResetPrompt: { get: () => ocrResetPrompt },
    setOcrResetPrompt: { get: () => setOcrResetPrompt },
    workflowJobRef: { get: () => workflowJobRef },
    orderDetail: { get: () => orderDetail },
    setOrderDetail: { get: () => setOrderDetail },
    faxHistoryLoading: { get: () => faxHistoryLoading },
    setFaxHistoryLoading: { get: () => setFaxHistoryLoading },
    faxHistoryRequestRef: { get: () => faxHistoryRequestRef },
    faxHistoryAbortRef: { get: () => faxHistoryAbortRef },
    ocrResults: { get: () => ocrResults },
    setOcrResults: { get: () => setOcrResults },
    ocrHistoryBeforeId: { get: () => ocrHistoryBeforeId },
    setOcrHistoryBeforeId: { get: () => setOcrHistoryBeforeId },
    ocrHistoryLoading: { get: () => ocrHistoryLoading },
    setOcrHistoryLoading: { get: () => setOcrHistoryLoading },
    ocrHistoryRequestRef: { get: () => ocrHistoryRequestRef },
    ocrHistoryAbortRef: { get: () => ocrHistoryAbortRef },
    inspection: { get: () => inspection },
    setInspection: { get: () => setInspection },
    rawInspection: { get: () => rawInspection },
    setRawInspection: { get: () => setRawInspection },
    ocrCompletionRefreshRef: { get: () => ocrCompletionRefreshRef },
    ocrDetailRequestRef: { get: () => ocrDetailRequestRef },
    ocrDetailAbortRef: { get: () => ocrDetailAbortRef },
    rawInspectionRequestRef: { get: () => rawInspectionRequestRef },
    rawInspectionAbortRef: { get: () => rawInspectionAbortRef },
    rawInspectionOpenRef: { get: () => rawInspectionOpenRef },
    rawInspectionJson: { get: () => rawInspectionJson },
    contextForm: { get: () => contextForm },
    setContextForm: { get: () => setContextForm },
    weekDraft: { get: () => weekDraft },
    setWeekDraft: { get: () => setWeekDraft },
    weekOptions: { get: () => weekOptions },
    setWeekOptions: { get: () => setWeekOptions },
    weekOptionsLoading: { get: () => weekOptionsLoading },
    setWeekOptionsLoading: { get: () => setWeekOptionsLoading },
    weekOptionsError: { get: () => weekOptionsError },
    setWeekOptionsError: { get: () => setWeekOptionsError },
    facilityOptions: { get: () => facilityOptions },
    setFacilityOptions: { get: () => setFacilityOptions },
    facilityOptionsLoading: { get: () => facilityOptionsLoading },
    setFacilityOptionsLoading: { get: () => setFacilityOptionsLoading },
    facilityOptionsError: { get: () => facilityOptionsError },
    setFacilityOptionsError: { get: () => setFacilityOptionsError },
    facilityTemplateStatus: { get: () => facilityTemplateStatus },
    setFacilityTemplateStatus: { get: () => setFacilityTemplateStatus },
    facilityResolvedConfig: { get: () => facilityResolvedConfig },
    setFacilityResolvedConfig: { get: () => setFacilityResolvedConfig },
    facilityTemplateColumns: { get: () => facilityTemplateColumns },
    setFacilityTemplateColumns: { get: () => setFacilityTemplateColumns },
    facilityTemplateColumnDraft: { get: () => facilityTemplateColumnDraft },
    setFacilityTemplateColumnDraft: { get: () => setFacilityTemplateColumnDraft },
    facilityTemplateMessage: { get: () => facilityTemplateMessage },
    setFacilityTemplateMessage: { get: () => setFacilityTemplateMessage },
    facilityTemplateSaving: { get: () => facilityTemplateSaving },
    setFacilityTemplateSaving: { get: () => setFacilityTemplateSaving },
    showFacilityTemplateEditor: { get: () => showFacilityTemplateEditor },
    setShowFacilityTemplateEditor: { get: () => setShowFacilityTemplateEditor },
    facilityTemplateSwapLeft: { get: () => facilityTemplateSwapLeft },
    setFacilityTemplateSwapLeft: { get: () => setFacilityTemplateSwapLeft },
    facilityTemplateSwapRight: { get: () => facilityTemplateSwapRight },
    setFacilityTemplateSwapRight: { get: () => setFacilityTemplateSwapRight },
    expandedCellCopyMode: { get: () => expandedCellCopyMode },
    setExpandedCellCopyMode: { get: () => setExpandedCellCopyMode },
    expandedCellCopySaving: { get: () => expandedCellCopySaving },
    setExpandedCellCopySaving: { get: () => setExpandedCellCopySaving },
    showExceptionRange: { get: () => showExceptionRange },
    setShowExceptionRange: { get: () => setShowExceptionRange },
    customWeekRangeStart: { get: () => customWeekRangeStart },
    setCustomWeekRangeStart: { get: () => setCustomWeekRangeStart },
    customWeekRangeEnd: { get: () => customWeekRangeEnd },
    setCustomWeekRangeEnd: { get: () => setCustomWeekRangeEnd },
    sheetJson: { get: () => sheetJson },
    setSheetJson: { get: () => setSheetJson },
    sheetJsonStale: { get: () => sheetJsonStale },
    setSheetJsonStale: { get: () => setSheetJsonStale },
    sheetPayload: { get: () => sheetPayload },
    setSheetPayloadState: { get: () => setSheetPayloadState },
    visibleStep: { get: () => visibleStep },
    setVisibleStep: { get: () => setVisibleStep },
    visibleStepReady: { get: () => visibleStepReady },
    setVisibleStepReady: { get: () => setVisibleStepReady },
    leavingAfterConfirmRef: { get: () => leavingAfterConfirmRef },
    displayEpoch: { get: () => displayEpoch },
    setDisplayEpoch: { get: () => setDisplayEpoch },
    displayLoading: { get: () => displayLoading },
    setDisplayLoading: { get: () => setDisplayLoading },
    displayRequestRef: { get: () => displayRequestRef },
    displayReadyRef: { get: () => displayReadyRef },
    initialDisplayReadRef: { get: () => initialDisplayReadRef },
    summaryDocumentRef: { get: () => summaryDocumentRef },
    storedQuadReview: { get: () => storedQuadReview },
    setQuadReview: { get: () => setQuadReview },
    quadReviewLoading: { get: () => quadReviewLoading },
    setQuadReviewLoading: { get: () => setQuadReviewLoading },
    quadReviewMessage: { get: () => quadReviewMessage },
    setQuadReviewMessage: { get: () => setQuadReviewMessage },
    manualQuadMode: { get: () => manualQuadMode },
    setManualQuadMode: { get: () => setManualQuadMode },
    manualQuadPoints: { get: () => manualQuadPoints },
    setManualQuadPoints: { get: () => setManualQuadPoints },
    faxRotation: { get: () => faxRotation },
    setFaxRotation: { get: () => setFaxRotation },
    storedHeaderAxisReview: { get: () => storedHeaderAxisReview },
    setHeaderAxisReview: { get: () => setHeaderAxisReview },
    headerAxisLoading: { get: () => headerAxisLoading },
    setHeaderAxisLoading: { get: () => setHeaderAxisLoading },
    headerAxisMessage: { get: () => headerAxisMessage },
    setHeaderAxisMessage: { get: () => setHeaderAxisMessage },
    headerAxisXs: { get: () => headerAxisXs },
    setHeaderAxisXs: { get: () => setHeaderAxisXs },
    draggingHeaderAxisIndex: { get: () => draggingHeaderAxisIndex },
    setDraggingHeaderAxisIndex: { get: () => setDraggingHeaderAxisIndex },
    headerAxisTimeoutSeconds: { get: () => headerAxisTimeoutSeconds },
    setHeaderAxisTimeoutSeconds: { get: () => setHeaderAxisTimeoutSeconds },
    selectedHeaderAxisIndex: { get: () => selectedHeaderAxisIndex },
    setSelectedHeaderAxisIndex: { get: () => setSelectedHeaderAxisIndex },
    headerAxisAddMode: { get: () => headerAxisAddMode },
    setHeaderAxisAddMode: { get: () => setHeaderAxisAddMode },
    storedRowAxisReview: { get: () => storedRowAxisReview },
    setRowAxisReview: { get: () => setRowAxisReview },
    rowAxisLoading: { get: () => rowAxisLoading },
    setRowAxisLoading: { get: () => setRowAxisLoading },
    rowAxisMessage: { get: () => rowAxisMessage },
    setRowAxisMessage: { get: () => setRowAxisMessage },
    rowAxisYs: { get: () => rowAxisYs },
    setRowAxisYs: { get: () => setRowAxisYs },
    rowDayBoundaries: { get: () => rowDayBoundaries },
    setRowDayBoundaries: { get: () => setRowDayBoundaries },
    recognitionReview: { get: () => recognitionReview },
    setRecognitionReview: { get: () => setRecognitionReview },
    recognitionValues: { get: () => recognitionValues },
    setRecognitionValues: { get: () => setRecognitionValues },
    recognitionReviewMode: { get: () => recognitionReviewMode },
    setRecognitionReviewMode: { get: () => setRecognitionReviewMode },
    draggingRowAxisIndex: { get: () => draggingRowAxisIndex },
    setDraggingRowAxisIndex: { get: () => setDraggingRowAxisIndex },
    selectedRowAxisIndex: { get: () => selectedRowAxisIndex },
    setSelectedRowAxisIndex: { get: () => setSelectedRowAxisIndex },
    rowAxisAddMode: { get: () => rowAxisAddMode },
    setRowAxisAddMode: { get: () => setRowAxisAddMode },
    storedPdfUrl: { get: () => storedPdfUrl },
    setPdfUrl: { get: () => setPdfUrl },
    pdfError: { get: () => pdfError },
    setPdfError: { get: () => setPdfError },
    selectedDocumentId: { get: () => selectedDocumentId },
    setSelectedDocumentIdState: { get: () => setSelectedDocumentIdState },
    busy: { get: () => busy },
    setBusyState: { get: () => setBusyState },
    busyGenerationRef: { get: () => busyGenerationRef },
    quadContextGenerationRef: { get: () => quadContextGenerationRef },
    quadReadGenerationRef: { get: () => quadReadGenerationRef },
    quadCommandGenerationRef: { get: () => quadCommandGenerationRef },
    quadAliveRef: { get: () => quadAliveRef },
    quadBusyOwnerRef: { get: () => quadBusyOwnerRef },
    busyActionRef: { get: () => busyActionRef },
    setBusy: { get: () => setBusy },
    setSelectedDocumentId: { get: () => setSelectedDocumentId },
    message: { get: () => message },
    setMessage: { get: () => setMessage },
    error: { get: () => error },
    setError: { get: () => setError },
    sheetConflict: { get: () => sheetConflict },
    setSheetConflict: { get: () => setSheetConflict },
    quantityOutputBlocked: { get: () => quantityOutputBlocked },
    setQuantityOutputBlocked: { get: () => setQuantityOutputBlocked },
    quantityJumpRef: { get: () => quantityJumpRef },
    step3LayoutMode: { get: () => step3LayoutMode },
    setStep3LayoutMode: { get: () => setStep3LayoutMode },
    ocrPreviewMode: { get: () => ocrPreviewMode },
    setOcrPreviewMode: { get: () => setOcrPreviewMode },
    preSaveChecks: { get: () => preSaveChecks },
    setPreSaveChecks: { get: () => setPreSaveChecks },
    preSaveStatus: { get: () => preSaveStatus },
    setPreSaveStatus: { get: () => setPreSaveStatus },
    focusedSheetCell: { get: () => focusedSheetCell },
    setFocusedSheetCell: { get: () => setFocusedSheetCell },
    sheetPayloadRef: { get: () => sheetPayloadRef },
    setSheetPayload: { get: () => setSheetPayload },
    pendingSheetCellEditsRef: { get: () => pendingSheetCellEditsRef },
    sheetDirtyRef: { get: () => sheetDirtyRef },
    unsavedSessionRef: { get: () => unsavedSessionRef },
    sheetEditGenerationRef: { get: () => sheetEditGenerationRef },
    refreshGenerationRef: { get: () => refreshGenerationRef },
    workflowRevisionRef: { get: () => workflowRevisionRef },
    selectedOcrResultRef: { get: () => selectedOcrResultRef },
    workflowEditorVersionsRef: { get: () => workflowEditorVersionsRef },
    sheetDirty: { get: () => sheetDirty },
    setSheetDirty: { get: () => setSheetDirty },
    ocrConfidenceDisplayMode: { get: () => ocrConfidenceDisplayMode },
    setOcrConfidenceDisplayMode: { get: () => setOcrConfidenceDisplayMode },
    sheetAutoEditResult: { get: () => sheetAutoEditResult },
    setSheetAutoEditResult: { get: () => setSheetAutoEditResult },
    localAnomalyReview: { get: () => localAnomalyReview },
    setLocalAnomalyReview: { get: () => setLocalAnomalyReview },
    selectedAutoEditIndex: { get: () => selectedAutoEditIndex },
    setSelectedAutoEditIndex: { get: () => setSelectedAutoEditIndex },
    selectedAnomalyIndex: { get: () => selectedAnomalyIndex },
    setSelectedAnomalyIndex: { get: () => setSelectedAnomalyIndex },
    columnFillTarget: { get: () => columnFillTarget },
    setColumnFillTarget: { get: () => setColumnFillTarget },
    columnFillValue: { get: () => columnFillValue },
    setColumnFillValue: { get: () => setColumnFillValue },
    swapLeftColumn: { get: () => swapLeftColumn },
    setSwapLeftColumn: { get: () => setSwapLeftColumn },
    swapRightColumn: { get: () => swapRightColumn },
    setSwapRightColumn: { get: () => setSwapRightColumn },
    ocrRunMode: { get: () => ocrRunMode },
    setOcrRunMode: { get: () => setOcrRunMode },
    llmProvider: { get: () => llmProvider },
    setLlmProvider: { get: () => setLlmProvider },
    llmPromptPreset: { get: () => llmPromptPreset },
    setLlmPromptPreset: { get: () => setLlmPromptPreset },
    llmModelMode: { get: () => llmModelMode },
    setLlmModelMode: { get: () => setLlmModelMode },
    llmCustomModel: { get: () => llmCustomModel },
    setLlmCustomModel: { get: () => setLlmCustomModel },
    ocrPrompt: { get: () => ocrPrompt },
    setOcrPrompt: { get: () => setOcrPrompt },
    downloadMessage: { get: () => downloadMessage },
    setDownloadMessage: { get: () => setDownloadMessage },
    outputPreview: { get: () => outputPreview },
    setOutputPreview: { get: () => setOutputPreview },
    outputPreviewMessage: { get: () => outputPreviewMessage },
    setOutputPreviewMessage: { get: () => setOutputPreviewMessage },
    outputPreviewLoading: { get: () => outputPreviewLoading },
    setOutputPreviewLoading: { get: () => setOutputPreviewLoading },
    overlayImageSize: { get: () => overlayImageSize },
    setOverlayImageSize: { get: () => setOverlayImageSize },
    overlayImageRef: { get: () => overlayImageRef },
    sheetAutoEditPollRef: { get: () => sheetAutoEditPollRef },
    sheetAutoEditJobInputRef: { get: () => sheetAutoEditJobInputRef },
    selectedOcr: { get: () => selectedOcr },
    documentVersionOptions: { get: () => documentVersionOptions },
    currentDocumentId: { get: () => currentDocumentId },
    effectiveSelectedDocumentId: { get: () => effectiveSelectedDocumentId },
    effectiveFaxRotation: { get: () => effectiveFaxRotation },
    quadContextRef: { get: () => quadContextRef },
    quadSourceRef: { get: () => quadSourceRef },
    quadAuth: { get: () => quadAuth },
    workingInputGenerationRef: { get: () => workingInputGenerationRef },
    pageOperationGenerationRef: { get: () => pageOperationGenerationRef },
    facilitySaveGenerationRef: { get: () => facilitySaveGenerationRef },
    copySaveGenerationRef: { get: () => copySaveGenerationRef },
    facilityReadGenerationRef: { get: () => facilityReadGenerationRef },
    capturePageOwner: { get: () => capturePageOwner },
    ownsPageContext: { get: () => ownsPageContext },
    ownsPageInput: { get: () => ownsPageInput },
    outputGenerationsRef: { get: () => outputGenerationsRef },
    outputEditorSignature: { get: () => outputEditorSignature },
    captureActionInput: { get: () => captureActionInput },
    ownsActionInput: { get: () => ownsActionInput },
    captureOutputInput: { get: () => captureOutputInput },
    outputOwnersRef: { get: () => outputOwnersRef },
    ownsOutputInput: { get: () => ownsOutputInput },
    retireOutput: { get: () => retireOutput },
    beginOutput: { get: () => beginOutput },
    ownsOutputPopup: { get: () => ownsOutputPopup },
    captureOutputPopup: { get: () => captureOutputPopup },
    pdfSourceOwnerRef: { get: () => pdfSourceOwnerRef },
    recognitionReviewOwnerRef: { get: () => recognitionReviewOwnerRef },
    pdfUrl: { get: () => pdfUrl },
    renderedInputGeneration: { get: () => renderedInputGeneration },
    axisReadGenerationRef: { get: () => axisReadGenerationRef },
    captureAxisOwner: { get: () => captureAxisOwner },
    ownsAxisInput: { get: () => ownsAxisInput },
    axisSourceRef: { get: () => axisSourceRef },
    captureQuadOwner: { get: () => captureQuadOwner },
    ownsQuadContext: { get: () => ownsQuadContext },
    ownsQuadInput: { get: () => ownsQuadInput },
    quadSource: { get: () => quadSource },
    quadReview: { get: () => quadReview },
    headerAxisReview: { get: () => headerAxisReview },
    rowAxisReview: { get: () => rowAxisReview },
    selectedDocumentVersion: { get: () => selectedDocumentVersion },
    invalidateSheetPreSaveChecks: { get: () => invalidateSheetPreSaveChecks },
    markSheetDirty: { get: () => markSheetDirty },
    markSheetJsonStale: { get: () => markSheetJsonStale },
    markSheetClean: { get: () => markSheetClean },
    editorVersion: { get: () => editorVersion },
    hasDirtyWorkflowEditor: { get: () => hasDirtyWorkflowEditor },
    hasUnsavedWorkflowInput: { get: () => hasUnsavedWorkflowInput },
    navigation: { get: () => navigation },
    confirmWorkflowReplacement: { get: () => confirmWorkflowReplacement },
    beginWorkflowEditorEdit: { get: () => beginWorkflowEditorEdit },
    finishWorkflowEditorEdit: { get: () => finishWorkflowEditorEdit },
    adoptReadWorkflow: { get: () => adoptReadWorkflow },
    canAdoptReadEditorInput: { get: () => canAdoptReadEditorInput },
    captureWorkflowInputVersion: { get: () => captureWorkflowInputVersion },
    workflowMutationConfig: { get: () => workflowMutationConfig },
    workflowFromMutationResponse: { get: () => workflowFromMutationResponse },
    adoptOwnWorkflowCommandResponse: { get: () => adoptOwnWorkflowCommandResponse },
    createActionBoundary: { get: () => createActionBoundary },
    executeWorkflowMutation: { get: () => executeWorkflowMutation },
    executeSheetValidation: { get: () => executeSheetValidation },
    discardSheetDraft: { get: () => discardSheetDraft },
    retireReplacedWorkflowInput: { get: () => retireReplacedWorkflowInput },
    applyPreSaveState: { get: () => applyPreSaveState },
    selectedOcrSheetReviewBaseUrl: { get: () => selectedOcrSheetReviewBaseUrl },
    selectedOcrOverlayUrl: { get: () => selectedOcrOverlayUrl },
    step3SheetReviewImageUrl: { get: () => step3SheetReviewImageUrl },
    step3PreviewImageUrl: { get: () => step3PreviewImageUrl },
    step3PreviewPdfUrl: { get: () => step3PreviewPdfUrl },
    canRenderSheetReviewValues: { get: () => canRenderSheetReviewValues },
    effectiveAnomalyReviewConfirmed: { get: () => effectiveAnomalyReviewConfirmed },
    effectiveSheetReviewConfirmed: { get: () => effectiveSheetReviewConfirmed },
    canSaveSheet: { get: () => canSaveSheet },
    getHeaderAxisTimeoutMs: { get: () => getHeaderAxisTimeoutMs },
    getHeaderAxisExpectedCount: { get: () => getHeaderAxisExpectedCount },
    selectedWeekValue: { get: () => selectedWeekValue },
    contextSuggestion: { get: () => contextSuggestion },
    selectedWeekRange: { get: () => selectedWeekRange },
    effectiveWeekStart: { get: () => effectiveWeekStart },
    effectiveWeekEnd: { get: () => effectiveWeekEnd },
    contextFacilityResolution: { get: () => contextFacilityResolution },
    contextReady: { get: () => contextReady },
    workflowContextConfirmed: { get: () => workflowContextConfirmed },
    facilityConfigReadKey: { get: () => facilityConfigReadKey },
    facilityConfigReadKeyRef: { get: () => facilityConfigReadKeyRef },
    facilitySaveReadOwnerRef: { get: () => facilitySaveReadOwnerRef },
    facilityConfigLoadedKey: { get: () => facilityConfigLoadedKey },
    setFacilityConfigLoadedKey: { get: () => setFacilityConfigLoadedKey },
    workflowBlockers: { get: () => workflowBlockers },
    menuAmountResolution: { get: () => menuAmountResolution },
    menuAmountBlocker: { get: () => menuAmountBlocker },
    menuAmountUnresolved: { get: () => menuAmountUnresolved },
    nativeStatusOwner: { get: () => nativeStatusOwner },
    commonJobStatus: { get: () => commonJobStatus },
    quantityContentEditable: { get: () => quantityContentEditable },
    ocrBindingError: { get: () => ocrBindingError },
    ocrJobErrorMessage: { get: () => ocrJobErrorMessage },
    ocrJobRecoveryAction: { get: () => ocrJobRecoveryAction },
    geometryReviewStep: { get: () => geometryReviewStep },
    geometryReviewPending: { get: () => geometryReviewPending },
    visibleWorkflowBlockers: { get: () => visibleWorkflowBlockers },
    recognitionReviewPending: { get: () => recognitionReviewPending },
    currentStateLabel: { get: () => currentStateLabel },
    canReviewQuad: { get: () => canReviewQuad },
    quadReviewRequired: { get: () => quadReviewRequired },
    stepLabels: { get: () => stepLabels },
    ocrPrerequisiteBlockers: { get: () => ocrPrerequisiteBlockers },
    selectedFacility: { get: () => selectedFacility },
    workflowFacilityOption: { get: () => workflowFacilityOption },
    workflowFacilityLabel: { get: () => workflowFacilityLabel },
    contextFacilityLabel: { get: () => contextFacilityLabel },
    facilityTemplateMissing: { get: () => facilityTemplateMissing },
    facilityTemplateDirty: { get: () => facilityTemplateDirty },
    facilityTemplateQuantitySummary: { get: () => facilityTemplateQuantitySummary },
    facilityTemplateColumnsUnresolved: { get: () => facilityTemplateColumnsUnresolved },
    facilityTemplateReadyForOcr: { get: () => facilityTemplateReadyForOcr },
    quantityColumnOptions: { get: () => quantityColumnOptions },
    bagRows: { get: () => bagRows },
    bagSummaryRows: { get: () => bagSummaryRows },
    bagSummaryGroups: { get: () => bagSummaryGroups },
    anomalyReview: { get: () => anomalyReview },
    pendingQuantityKeys: { get: () => pendingQuantityKeys },
    jumpToQuantityReview: { get: () => jumpToQuantityReview },
    anomalyWarnings: { get: () => anomalyWarnings },
    anomalyCellMap: { get: () => anomalyCellMap },
    autoEditPatches: { get: () => autoEditPatches },
    autoEditCellMap: { get: () => autoEditCellMap },
    ocrOverlayItemMap: { get: () => ocrOverlayItemMap },
    targetCells: { get: () => targetCells },
    targetCellMap: { get: () => targetCellMap },
    focusedTargetCell: { get: () => focusedTargetCell },
    overlayCoordinateMax: { get: () => overlayCoordinateMax },
    overlayCoordinateTransform: { get: () => overlayCoordinateTransform },
    resolveTargetOverlayBox: { get: () => resolveTargetOverlayBox },
    renderedTargetCells: { get: () => renderedTargetCells },
    sheetReviewItems: { get: () => sheetReviewItems },
    focusedTargetBox: { get: () => focusedTargetBox },
    focusedField: { get: () => focusedField },
    focusedFieldAliases: { get: () => focusedFieldAliases },
    focusedRowBox: { get: () => focusedRowBox },
    focusedColumnBox: { get: () => focusedColumnBox },
    resolvedLlmModel: { get: () => resolvedLlmModel },
    applyWeekValue: { get: () => applyWeekValue },
    applyCanonicalFacilityContext: { get: () => applyCanonicalFacilityContext },
    applyContextSuggestion: { get: () => applyContextSuggestion },
    refreshAll: { get: () => refreshAll },
    loadFaxHistoryPage: { get: () => loadFaxHistoryPage },
    loadOcrHistoryPage: { get: () => loadOcrHistoryPage },
    loadOcrResultDetail: { get: () => loadOcrResultDetail },
    loadRawInspection: { get: () => loadRawInspection },
    loadFacilityTemplateStatus: { get: () => loadFacilityTemplateStatus },
    runAction: { get: () => runAction },
    loadRecognitionReview: { get: () => loadRecognitionReview },
    saveRecognitionReview: { get: () => saveRecognitionReview },
    openRecognitionResume: { get: () => openRecognitionResume },
    loadRecognitionAcceptance: { get: () => loadRecognitionAcceptance },
    acceptRecognitionReview: { get: () => acceptRecognitionReview },
    recognitionDisplayCells: { get: () => recognitionDisplayCells },
    canEditRecognitionReview: { get: () => canEditRecognitionReview },
    beginRecognitionEdit: { get: () => beginRecognitionEdit },
    closeRecognitionReview: { get: () => closeRecognitionReview },
    confirmContext: { get: () => confirmContext },
    updateFacilityTemplateColumn: { get: () => updateFacilityTemplateColumn },
    applyFacilityTemplateColumnSwap: { get: () => applyFacilityTemplateColumnSwap },
    applySelectedFacilityTemplateColumnSwap: { get: () => applySelectedFacilityTemplateColumnSwap },
    appendFacilityTemplateColumn: { get: () => appendFacilityTemplateColumn },
    deleteFacilityTemplateColumn: { get: () => deleteFacilityTemplateColumn },
    saveFacilityTemplateColumns: { get: () => saveFacilityTemplateColumns },
    updateExpandedCellCopyMode: { get: () => updateExpandedCellCopyMode },
    applyCustomWeekRange: { get: () => applyCustomWeekRange },
    loadQuadReview: { get: () => loadQuadReview },
    saveQuadAndRerun: { get: () => saveQuadAndRerun },
    loadAxisReview: { get: () => loadAxisReview },
    saveAxisAndRerun: { get: () => saveAxisAndRerun },
    loadHeaderAxisReview: { get: () => loadHeaderAxisReview },
    saveHeaderAxisAndRerun: { get: () => saveHeaderAxisAndRerun },
    loadRowAxisReview: { get: () => loadRowAxisReview },
    saveRowAxisAndRerun: { get: () => saveRowAxisAndRerun },
    handleQuadImageClick: { get: () => handleQuadImageClick },
    headerAxisPointerToCanvasX: { get: () => headerAxisPointerToCanvasX },
    moveHeaderAxis: { get: () => moveHeaderAxis },
    normalizeHeaderAxisXs: { get: () => normalizeHeaderAxisXs },
    addHeaderAxisAt: { get: () => addHeaderAxisAt },
    deleteSelectedHeaderAxis: { get: () => deleteSelectedHeaderAxis },
    resetHeaderAxisXs: { get: () => resetHeaderAxisXs },
    handleHeaderAxisPointerMove: { get: () => handleHeaderAxisPointerMove },
    handleHeaderAxisCanvasClick: { get: () => handleHeaderAxisCanvasClick },
    rowAxisPointerToCanvasY: { get: () => rowAxisPointerToCanvasY },
    normalizeRowAxisYs: { get: () => normalizeRowAxisYs },
    moveRowAxis: { get: () => moveRowAxis },
    addRowAxisAt: { get: () => addRowAxisAt },
    deleteSelectedRowAxis: { get: () => deleteSelectedRowAxis },
    resetRowAxisYs: { get: () => resetRowAxisYs },
    handleRowAxisPointerMove: { get: () => handleRowAxisPointerMove },
    handleRowAxisCanvasClick: { get: () => handleRowAxisCanvasClick },
    runOcr: { get: () => runOcr },
    selectOcr: { get: () => selectOcr },
    deleteOcr: { get: () => deleteOcr },
    resetOcrSelection: { get: () => resetOcrSelection },
    confirmOcrReset: { get: () => confirmOcrReset },
    restoreOcrSelection: { get: () => restoreOcrSelection },
    generateSheetFromSelectedOcr: { get: () => generateSheetFromSelectedOcr },
    getSheetPayloadForAction: { get: () => getSheetPayloadForAction },
    refreshSheetJsonForDetails: { get: () => refreshSheetJsonForDetails },
    flushPendingSheetCellEdits: { get: () => flushPendingSheetCellEdits },
    updateSheetCell: { get: () => updateSheetCell },
    focusSheetInput: { get: () => focusSheetInput },
    confirmQuantityBlank: { get: () => confirmQuantityBlank },
    handleSheetInputKeyDown: { get: () => handleSheetInputKeyDown },
    selectAnomalyWarning: { get: () => selectAnomalyWarning },
    selectAutoEditPatch: { get: () => selectAutoEditPatch },
    fillQuantityColumn: { get: () => fillQuantityColumn },
    swapQuantityColumns: { get: () => swapQuantityColumns },
    applyVisibleOcrSuggestions: { get: () => applyVisibleOcrSuggestions },
    readOwnedSheetJob: { get: () => readOwnedSheetJob },
    acceptSheetJobStatus: { get: () => acceptSheetJobStatus },
    readSheetConflict: { get: () => readSheetConflict },
    settleOwnedSheetJob: { get: () => settleOwnedSheetJob },
    pollSheetAutoEditJob: { get: () => pollSheetAutoEditJob },
    proposeSheetAutoEdit: { get: () => proposeSheetAutoEdit },
    applySheetAutoEditPatches: { get: () => applySheetAutoEditPatches },
    applySingleSheetAutoEditPatch: { get: () => applySingleSheetAutoEditPatch },
    dismissSingleSheetAutoEditPatch: { get: () => dismissSingleSheetAutoEditPatch },
    applyAnomalyCorrections: { get: () => applyAnomalyCorrections },
    applySingleAnomalyCorrection: { get: () => applySingleAnomalyCorrection },
    dismissSingleAnomalyWarning: { get: () => dismissSingleAnomalyWarning },
    saveSheet: { get: () => saveSheet },
    runBagging: { get: () => runBagging },
    runAnomalyReview: { get: () => runAnomalyReview },
    showSheetReview: { get: () => showSheetReview },
    finalConfirm: { get: () => finalConfirm },
    extractFilename: { get: () => extractFilename },
    openOutput: { get: () => openOutput },
    openHtmlOutput: { get: () => openHtmlOutput },
    outputPreviewLabels: { get: () => outputPreviewLabels },
    loadOutputPreview: { get: () => loadOutputPreview },
    quadImageSrc: { get: () => quadImageSrc },
    quadImageWidth: { get: () => quadImageWidth },
    quadImageHeight: { get: () => quadImageHeight },
    suggestedQuad: { get: () => suggestedQuad },
    activeQuad: { get: () => activeQuad },
    quadPolylinePoints: { get: () => quadPolylinePoints },
    headerAxisImageSrc: { get: () => headerAxisImageSrc },
    headerAxisImageWidth: { get: () => headerAxisImageWidth },
    headerAxisImageHeight: { get: () => headerAxisImageHeight },
    headerAxisCropX0: { get: () => headerAxisCropX0 },
    headerAxisCropY0: { get: () => headerAxisCropY0 },
    headerAxisYLevels: { get: () => headerAxisYLevels },
    headerAxisDisplayYLevels: { get: () => headerAxisDisplayYLevels },
    headerAxisExpectedCount: { get: () => headerAxisExpectedCount },
    headerAxisCountWarning: { get: () => headerAxisCountWarning },
    rowAxisImageSrc: { get: () => rowAxisImageSrc },
    rowAxisImageWidth: { get: () => rowAxisImageWidth },
    rowAxisImageHeight: { get: () => rowAxisImageHeight },
    rowAxisQuality: { get: () => rowAxisQuality },
    rowAxisWarning: { get: () => rowAxisWarning },
    currentFaxVersion: { get: () => currentFaxVersion },
    faxVersionCount: { get: () => faxVersionCount },
    faxVersionLabel: { get: () => faxVersionLabel },
    selectedFaxVersionLabel: { get: () => selectedFaxVersionLabel },
    workflowInputReady: { get: () => workflowInputReady },
  });
  const { router, orderId, activeOrderIdRef, leavingAfterConfirmRef, busy, setBusyState, busyGenerationRef, quadContextGenerationRef, quadReadGenerationRef, quadCommandGenerationRef, quadAliveRef, quadBusyOwnerRef, busyActionRef, message, setMessage, error, setError, unsavedSessionRef, workflowRevisionRef, selectedOcrResultRef, workflowEditorVersionsRef, setBusy, quadAuth, capturePageOwner, ownsPageContext, ownsPageInput, editorVersion, hasDirtyWorkflowEditor, hasUnsavedWorkflowInput, confirmWorkflowReplacement, beginWorkflowEditorEdit, finishWorkflowEditorEdit, canAdoptReadEditorInput, captureWorkflowInputVersion, workflowMutationConfig, workflowFromMutationResponse, adoptOwnWorkflowCommandResponse, createActionBoundary, executeWorkflowMutation, retireReplacedWorkflowInput, selectedDocumentId, setSelectedDocumentIdState, setSelectedDocumentId } = useWorkflowOwner(runtime);
  const { orderDetail, setOrderDetail, faxHistoryLoading, setFaxHistoryLoading, faxHistoryRequestRef, faxHistoryAbortRef, ocrHistoryBeforeId, setOcrHistoryBeforeId, ocrHistoryLoading, setOcrHistoryLoading, ocrHistoryRequestRef, ocrHistoryAbortRef, inspection, setInspection, rawInspection, setRawInspection, ocrDetailRequestRef, ocrDetailAbortRef, rawInspectionRequestRef, rawInspectionAbortRef, rawInspectionOpenRef, rawInspectionJson, loadFaxHistoryPage, loadOcrHistoryPage, loadOcrResultDetail, loadRawInspection } = useWorkflowHistory(runtime);
  const { contextForm, setContextForm, weekDraft, setWeekDraft, weekOptions, setWeekOptions, weekOptionsLoading, setWeekOptionsLoading, weekOptionsError, setWeekOptionsError, facilityOptions, setFacilityOptions, facilityOptionsLoading, setFacilityOptionsLoading, facilityOptionsError, setFacilityOptionsError, facilityTemplateStatus, setFacilityTemplateStatus, facilityResolvedConfig, setFacilityResolvedConfig, facilityTemplateColumns, setFacilityTemplateColumns, facilityTemplateColumnDraft, setFacilityTemplateColumnDraft, facilityTemplateMessage, setFacilityTemplateMessage, facilityTemplateSaving, setFacilityTemplateSaving, showFacilityTemplateEditor, setShowFacilityTemplateEditor, facilityTemplateSwapLeft, setFacilityTemplateSwapLeft, facilityTemplateSwapRight, setFacilityTemplateSwapRight, expandedCellCopyMode, setExpandedCellCopyMode, expandedCellCopySaving, setExpandedCellCopySaving, showExceptionRange, setShowExceptionRange, customWeekRangeStart, setCustomWeekRangeStart, customWeekRangeEnd, setCustomWeekRangeEnd, applyWeekValue, applyCanonicalFacilityContext, applyContextSuggestion, loadFacilityTemplateStatus, confirmContext, updateFacilityTemplateColumn, applyFacilityTemplateColumnSwap, applySelectedFacilityTemplateColumnSwap, appendFacilityTemplateColumn, deleteFacilityTemplateColumn, saveFacilityTemplateColumns, updateExpandedCellCopyMode, applyCustomWeekRange } = useWorkflowContext(runtime);
  const { storedQuadReview, setQuadReview, quadReviewLoading, setQuadReviewLoading, quadReviewMessage, setQuadReviewMessage, manualQuadMode, setManualQuadMode, manualQuadPoints, setManualQuadPoints, faxRotation, setFaxRotation, storedHeaderAxisReview, setHeaderAxisReview, headerAxisLoading, setHeaderAxisLoading, headerAxisMessage, setHeaderAxisMessage, headerAxisXs, setHeaderAxisXs, draggingHeaderAxisIndex, setDraggingHeaderAxisIndex, headerAxisTimeoutSeconds, setHeaderAxisTimeoutSeconds, selectedHeaderAxisIndex, setSelectedHeaderAxisIndex, headerAxisAddMode, setHeaderAxisAddMode, storedRowAxisReview, setRowAxisReview, rowAxisLoading, setRowAxisLoading, rowAxisMessage, setRowAxisMessage, rowAxisYs, setRowAxisYs, rowDayBoundaries, setRowDayBoundaries, draggingRowAxisIndex, setDraggingRowAxisIndex, selectedRowAxisIndex, setSelectedRowAxisIndex, rowAxisAddMode, setRowAxisAddMode, captureAxisOwner, ownsAxisInput, captureQuadOwner, ownsQuadContext, ownsQuadInput, getHeaderAxisTimeoutMs, getHeaderAxisExpectedCount, loadQuadReview, saveQuadAndRerun, loadAxisReview, saveAxisAndRerun, loadHeaderAxisReview, saveHeaderAxisAndRerun, loadRowAxisReview, saveRowAxisAndRerun, handleQuadImageClick, headerAxisPointerToCanvasX, moveHeaderAxis, normalizeHeaderAxisXs, addHeaderAxisAt, deleteSelectedHeaderAxis, resetHeaderAxisXs, handleHeaderAxisPointerMove, handleHeaderAxisCanvasClick, rowAxisPointerToCanvasY, normalizeRowAxisYs, moveRowAxis, addRowAxisAt, deleteSelectedRowAxis, resetRowAxisYs, handleRowAxisPointerMove, handleRowAxisCanvasClick } = useGeometryReview(runtime);
  const { recognitionReview, setRecognitionReview, recognitionValues, setRecognitionValues, recognitionReviewMode, setRecognitionReviewMode, loadRecognitionReview, saveRecognitionReview, openRecognitionResume, loadRecognitionAcceptance, acceptRecognitionReview, canEditRecognitionReview, beginRecognitionEdit, closeRecognitionReview } = useRecognitionReview(runtime);
  const { sheetJson, setSheetJson, sheetJsonStale, setSheetJsonStale, sheetPayload, setSheetPayloadState, sheetConflict, setSheetConflict, quantityOutputBlocked, setQuantityOutputBlocked, quantityJumpRef, step3LayoutMode, setStep3LayoutMode, ocrPreviewMode, setOcrPreviewMode, preSaveChecks, setPreSaveChecks, preSaveStatus, setPreSaveStatus, focusedSheetCell, setFocusedSheetCell, sheetPayloadRef, pendingSheetCellEditsRef, sheetDirtyRef, sheetEditGenerationRef, sheetDirty, setSheetDirty, ocrConfidenceDisplayMode, setOcrConfidenceDisplayMode, sheetAutoEditResult, setSheetAutoEditResult, localAnomalyReview, setLocalAnomalyReview, selectedAutoEditIndex, setSelectedAutoEditIndex, selectedAnomalyIndex, setSelectedAnomalyIndex, columnFillTarget, setColumnFillTarget, columnFillValue, setColumnFillValue, swapLeftColumn, setSwapLeftColumn, swapRightColumn, setSwapRightColumn, overlayImageSize, setOverlayImageSize, overlayImageRef, sheetAutoEditPollRef, sheetAutoEditJobInputRef, setSheetPayload, invalidateSheetPreSaveChecks, markSheetDirty, markSheetJsonStale, markSheetClean, executeSheetValidation, discardSheetDraft, applyPreSaveState, generateSheetFromSelectedOcr, getSheetPayloadForAction, refreshSheetJsonForDetails, flushPendingSheetCellEdits, updateSheetCell, focusSheetInput, confirmQuantityBlank, handleSheetInputKeyDown, selectAnomalyWarning, selectAutoEditPatch, fillQuantityColumn, swapQuantityColumns, applyVisibleOcrSuggestions, readOwnedSheetJob, acceptSheetJobStatus, readSheetConflict, settleOwnedSheetJob, pollSheetAutoEditJob, proposeSheetAutoEdit, applySheetAutoEditPatches, applySingleSheetAutoEditPatch, dismissSingleSheetAutoEditPatch, applyAnomalyCorrections, applySingleAnomalyCorrection, dismissSingleAnomalyWarning, saveSheet, runAnomalyReview, showSheetReview } = useWorkflowSheet(runtime);
  const { amountFailure, downloadMessage, setDownloadMessage, outputPreview, setOutputPreview, outputPreviewMessage, setOutputPreviewMessage, outputPreviewLoading, setOutputPreviewLoading, outputEditorSignature, captureOutputInput, ownsOutputInput, retireOutput, beginOutput, ownsOutputPopup, captureOutputPopup, runBagging, finalConfirm, extractFilename, openOutput, openHtmlOutput, loadOutputPreview } = useWorkflowOutput(runtime);
  const { workflow, setWorkflow, ocrResetPrompt, setOcrResetPrompt, workflowJobRef, ocrResults, setOcrResults, ocrCompletionRefreshRef, visibleStep, setVisibleStep, visibleStepReady, setVisibleStepReady, displayEpoch, setDisplayEpoch, displayLoading, setDisplayLoading, displayRequestRef, displayReadyRef, initialDisplayReadRef, summaryDocumentRef, storedPdfUrl, setPdfUrl, pdfError, setPdfError, refreshGenerationRef, ocrRunMode, setOcrRunMode, llmProvider, setLlmProvider, llmPromptPreset, setLlmPromptPreset, llmModelMode, setLlmModelMode, llmCustomModel, setLlmCustomModel, ocrPrompt, setOcrPrompt, captureActionInput, ownsActionInput, adoptReadWorkflow, jumpToQuantityReview, resolveTargetOverlayBox, refreshAll, runAction, runOcr, selectOcr, deleteOcr, resetOcrSelection, confirmOcrReset, restoreOcrSelection } = useOrderWorkflow(runtime);

  const selectedOcr = useMemo(
    () => ocrResults.find((item) => item.selected || item.ocr_result_id === workflow?.selected_ocr_result_id) || null,
    [ocrResults, workflow?.selected_ocr_result_id],
  );

  const documentVersionOptions = useMemo(() => {
    const versions = Array.isArray(orderDetail?.versions) ? orderDetail.versions : [];
    return [...versions]
      .filter((version) => String(version.document_id || "").trim())
      .sort((left, right) => Number(left.version_no || 0) - Number(right.version_no || 0));
  }, [orderDetail?.versions]);

  const currentDocumentId = String(
    orderDetail?.current_version?.document_id
    || documentVersionOptions.find((version) => version.is_current)?.document_id
    || "",
  ).trim();

  const effectiveSelectedDocumentId = selectedDocumentId || currentDocumentId;

  const effectiveFaxRotation = faxRotation ?? (
    workflow?.ocr_job?.selected_document_id === effectiveSelectedDocumentId
      ? workflow.ocr_job.fax_rotation_degrees : null
  ) ?? (workflow?.quad_override?.source_receipt?.selected_pdf_receipt?.document_id === effectiveSelectedDocumentId
    ? workflow?.quad_override?.rotation_degrees : null) ?? 0;

  const { quadContextRef } = useWorkflowOwnerSource1(runtime);

  if (quadContextRef.current.orderId!==orderId || quadContextRef.current.documentId!==effectiveSelectedDocumentId || quadContextRef.current.route!==router.asPath) {
    ++quadContextGenerationRef.current;
    quadContextRef.current={orderId,documentId:effectiveSelectedDocumentId,route:router.asPath};
  }

  const { quadSourceRef } = useWorkflowOwnerSource2(runtime);

  const { workingInputGenerationRef } = useWorkflowOwnerSource3(runtime);

  const { pageOperationGenerationRef } = useWorkflowOwnerSource4(runtime);

  const { facilitySaveGenerationRef, copySaveGenerationRef } = useWorkflowContextSource5(runtime);

  const { facilityReadGenerationRef } = useWorkflowContextSource6(runtime);

  const { outputGenerationsRef } = useWorkflowOutputSource7(runtime);

  const { outputOwnersRef } = useWorkflowOutputSource8(runtime);

  useWorkflowOutputEffect9(runtime);

  const { pdfSourceOwnerRef } = useWorkflowOwnerSource10(runtime);

  const { recognitionReviewOwnerRef } = useWorkflowOwnerSource11(runtime);

  const pdfUrl = pdfSourceOwnerRef.current && ownsPageContext(pdfSourceOwnerRef.current) ? storedPdfUrl : "";

  const renderedInputGeneration=workingInputGenerationRef.current;

  const { axisReadGenerationRef } = useWorkflowOwnerSource12(runtime);

  const { axisSourceRef } = useWorkflowOwnerSource13(runtime);

  const quadSource=quadSourceRef.current;

  const quadReview=quadSource && quadAliveRef.current && quadSource.auth===quadAuth()
    && quadSource.generation===quadContextGenerationRef.current
    && sameRecordedValue(quadSource.context,quadContextRef.current) ? storedQuadReview : null;

  const headerAxisReview=axisSourceRef.current.header && ownsPageContext(axisSourceRef.current.header.own) ? storedHeaderAxisReview : null;

  const rowAxisReview=axisSourceRef.current.row && ownsPageContext(axisSourceRef.current.row.own) ? storedRowAxisReview : null;

  useWorkflowOwnerEffect14(runtime);

  useOrderWorkflowEffect15(runtime);

  const selectedDocumentVersion = documentVersionOptions.find(
    (version) => String(version.document_id || "").trim() === effectiveSelectedDocumentId,
  ) || null;

  const { navigation } = useWorkflowOwnerSource16(runtime);

  const selectedOcrSheetReviewBaseUrl = String(selectedOcr?.sheet_review_base_url || "").trim();

  const selectedOcrOverlayUrl = String(selectedOcr?.overlay_url || "").trim();

  const step3SheetReviewImageUrl = selectedOcrSheetReviewBaseUrl || selectedOcrOverlayUrl;

  const step3PreviewImageUrl = ocrPreviewMode === "sheet" ? step3SheetReviewImageUrl : selectedOcrOverlayUrl;

  const step3PreviewPdfUrl = ocrPreviewMode === "original" || (ocrPreviewMode === "sheet" && !step3PreviewImageUrl)
    ? pdfUrl
    : "";

  const canRenderSheetReviewValues = ocrPreviewMode === "sheet" && Boolean(selectedOcrSheetReviewBaseUrl);

  const effectiveAnomalyReviewConfirmed = Boolean(preSaveStatus.anomaly_review_confirmed);

  const effectiveSheetReviewConfirmed = Boolean(preSaveStatus.sheet_review_confirmed);

  const canSaveSheet = Boolean(
    !displayLoading && displayReadyRef.current === "sheet" && workflow?.selected_ocr_result_id
    && sheetPayload
    && effectiveAnomalyReviewConfirmed
    && effectiveSheetReviewConfirmed,
  );

  const selectedWeekValue = useMemo(
    () => normalizeConcreteWeekValue(weekDraft) || weekValueFromRange(contextForm.week_start, contextForm.week_end),
    [contextForm.week_end, contextForm.week_start, weekDraft],
  );

  const contextSuggestion = workflow?.context_suggestion || null;

  const selectedWeekRange = useMemo(() => weekRangeFromValue(selectedWeekValue), [selectedWeekValue]);

  const effectiveWeekStart = contextForm.week_start || selectedWeekRange.week_start;

  const effectiveWeekEnd = contextForm.week_end || selectedWeekRange.week_end;

  const contextFacilityResolution = useMemo(
    () => resolveCanonicalFacility(
      contextForm.facility_id,
      facilityOptions,
      facilityOptionsLoading,
      facilityOptionsError,
    ),
    [contextForm.facility_id, facilityOptions, facilityOptionsError, facilityOptionsLoading],
  );

  const contextReady = Boolean(
    contextFacilityResolution.status === "ready" && effectiveWeekStart && effectiveWeekEnd,
  );

  const workflowContextConfirmed = Boolean(
    workflow?.facility_id
      && workflow?.week_start
      && workflow?.week_end
      && !["uploaded", "facility_template_unresolved", "template_version_mismatch"].includes(String(workflow?.state || "")),
  );

  const facilityConfigReadKey = JSON.stringify([orderId, contextForm.facility_id, effectiveWeekStart, effectiveWeekEnd,
    workflowContextConfirmed, workflow?.facility_id, workflow?.week_start, workflow?.week_end, workflow?.template_version_id, workflow?.revision]);

  const { facilityConfigReadKeyRef } = useWorkflowContextSource17(runtime);

  facilityConfigReadKeyRef.current = facilityConfigReadKey;

  const { facilitySaveReadOwnerRef } = useWorkflowContextSource18(runtime);

  const [facilityConfigLoadedKey, setFacilityConfigLoadedKey] = useState("");

  const workflowBlockers = Array.isArray(workflow?.blockers)
    ? workflow.blockers.map((item) => String(item || "").trim()).filter(Boolean)
    : [];

  const failedResolution = amountFailure?.orderId === orderId
    && amountFailure?.revision === workflow?.revision
    && amountFailure?.sheetId === workflow?.saved_sheet_id
    && amountFailure?.workflowRef === workflow
    && amountFailure?.displayEpoch === displayEpoch
    ? amountFailure?.resolution : undefined;
  const menuAmountResolution = failedResolution ?? workflow?.menu_amount_resolution
    ?? (workflow?.saved_sheet_id ? undefined : orderDetail?.menu_amount_resolution);

  const menuAmountBlocker = menuAmountResolution?.blocker || "menu_amount_unresolved";

  const menuAmountUnresolved = menuAmountResolution?.status === "unresolved"
    || workflowBlockers.includes("menu_amount_unresolved");

  if (menuAmountUnresolved && !workflowBlockers.includes(menuAmountBlocker)) {
    workflowBlockers.push(menuAmountBlocker);
  }

  const nativeStatusOwner = nativeOcrOwner(workflow?.ocr_job, orderId);

  const commonJobStatus = workflow?.order_id === orderId
    && workflow?.ocr_job?.order_id === orderId
    && Boolean(workflow?.ocr_job?.ocr_job_id)
    && workflow?.common_job_status?.domain === "hospital"
    && workflow.common_job_status.jobId === workflow.ocr_job.ocr_job_id
    && ("native_ingest" in workflow.ocr_job
      ? nativeStatusOwner !== null && workflow.common_job_status.attemptIdentity === nativeStatusOwner.executionId
      : workflow.common_job_status.attemptIdentity === (workflow.ocr_job.workflow_attempt_id ?? null))
    ? workflow.common_job_status : null;

  const quantityContentEditable = workflow?.ocr_job?.quantity_content_editable === true;

  const ocrBindingError = workflow && "ocr_job_binding_error" in workflow
    ? workflow.ocr_job_binding_error : orderDetail?.ocr_job_binding_error;

  const ocrJobErrorMessage = ocrBindingError ? describeWorkflowBlocker(ocrBindingError) : quantityContentEditable ? "" : String(
    workflow?.ocr_job?.error_user_message
      || workflow?.ocr_job?.error_detail
      || workflow?.ocr_job?.error_message
      || workflow?.ocr_job?.error
      || "",
  ).trim();

  const ocrJobRecoveryAction = quantityContentEditable ? "" : String(workflow?.ocr_job?.recovery_action || "").trim();

  const geometryReviewStep = ({review_or_edit_quad: 1.5, review_header_boundaries: 1.6, review_row_day_boundaries: 1.7} as Record<string, number>)[ocrJobRecoveryAction];

  const geometryReviewPending = workflow?.state === "ocr_failed" && Boolean(geometryReviewStep);

  const visibleWorkflowBlockers = geometryReviewPending
    ? workflowBlockers.filter((item) => item !== workflow?.ocr_job?.error
      && item !== workflow?.ocr_job?.error_detail)
    : workflowBlockers;

  const recognitionReviewPending = workflow?.state === "ocr_failed"
    && workflow?.ocr_job?.result_state === "review_required"
    && ocrJobRecoveryAction === "review_recognition_cells";

  const currentStateLabel = quantityContentEditable && workflow?.state === "ocr_failed"
    ? "Step2: シートを作成できます"
    : geometryReviewPending ? "原本の位置確認待ち" : recognitionReviewPending ? "Step2: 読み取り結果の確認待ち" : stateLabel(workflow?.state);

  const canReviewQuad = Boolean(orderId && workflowContextConfirmed && workflow?.template_version_id);

  const quadReviewRequired = ocrJobRecoveryAction === "review_or_edit_quad"
    || workflowBlockers.includes("quad_estimation_failed")
    || Boolean(workflow?.quad_override?.quad_px?.length);

  const stepLabels = useMemo(() => {
    const labels = [baseStepLabels[0]];
    if (canReviewQuad || quadReviewRequired || visibleStep === 1.5) labels.push({ step: 1.5, label: "4点確認/補正" });
    if (canReviewQuad || visibleStep === 1.6) labels.push({ step: 1.6, label: "列の確認" });
    if (canReviewQuad || visibleStep === 1.7) labels.push({ step: 1.7, label: "行・日付の確認" });
    labels.push(...baseStepLabels.slice(1));
    return labels;
  }, [canReviewQuad, quadReviewRequired, visibleStep]);

  const ocrPrerequisiteBlockers = workflowBlockers.filter((item) =>
    [
      "menu_entries_missing",
      "monthly_menu_object_missing",
      "monthly_menu_lookup_failed",
      "monthly_menu_facility_scope_missing",
      "week_unresolved",
      "quantity_template_identity_duplicate",
      "quantity_template_alias_collision",
    ].includes(item),
  );

  const selectedFacility = contextFacilityResolution.option;

  const workflowFacilityOption = useMemo(
    () => facilityOptions.find((option) => option.id === workflow?.facility_id) || null,
    [facilityOptions, workflow?.facility_id],
  );

  const workflowFacilityLabel = workflow?.facility_id
    ? (workflowFacilityOption ? formatFacilityLabel(workflowFacilityOption) : workflow.facility_id)
    : "未設定";

  const contextFacilityLabel = contextForm.facility_id
    ? (selectedFacility ? formatFacilityLabel(selectedFacility) : contextForm.facility_id)
    : "未設定";

  const facilityTemplateMissing = Boolean(
    contextForm.facility_id
      && !facilityTemplateStatus.loading
      && !facilityTemplateStatus.error
      && facilityTemplateStatus.facilityId === contextForm.facility_id
      && !facilityTemplateStatus.templateId,
  );

  const facilityTemplateDirty = useMemo(
    () => JSON.stringify(facilityTemplateColumns) !== JSON.stringify(facilityTemplateColumnDraft),
    [facilityTemplateColumnDraft, facilityTemplateColumns],
  );

  const facilityTemplateQuantitySummary = useMemo(
    () => facilityTemplateColumns
      .filter((column) => isQuantityRole(column.role))
      .map((column) => column.header || defaultHeaderForFacilityTemplateColumn(column))
      .filter(Boolean),
    [facilityTemplateColumns],
  );

  const facilityTemplateColumnsUnresolved = Boolean(
    contextForm.facility_id
      && !facilityTemplateStatus.loading
      && facilityTemplateStatus.facilityId === contextForm.facility_id
      && facilityTemplateStatus.templateId
      && facilityTemplateColumns.length === 0,
  );

  const facilityTemplateReadyForOcr = Boolean(
    contextForm.facility_id
      && facilityConfigLoadedKey === facilityConfigReadKey
      && !facilityTemplateStatus.loading
      && facilityTemplateStatus.facilityId === contextForm.facility_id
      && facilityTemplateStatus.templateId
      && facilityTemplateColumns.length > 0
      && !facilityTemplateMissing
      && !facilityTemplateColumnsUnresolved
      && !facilityTemplateDirty,
  );

  const quantityColumnOptions = useMemo(() => {
    if (!sheetPayload) return [];
    return sheetPayload.fields
      .map((field, idx) => ({ field, idx, label: sheetPayload.header[idx] || field }))
      .filter((item) => !isLockedSheetField(item.field));
  }, [sheetPayload]);

  const bagRows = useMemo(
    () => extractWorkflowBagRows(inspection?.bagging_result),
    [inspection?.bagging_result],
  );

  const bagSummaryRows = useMemo(
    () => buildWorkflowBagSummaryRows(bagRows),
    [bagRows],
  );

  const bagSummaryGroups = useMemo(
    () => groupWorkflowBagRowsByDate(bagSummaryRows),
    [bagSummaryRows],
  );

  const anomalyReview = useMemo(() => {
    const review = localAnomalyReview || inspection?.anomaly_review;
    return review && typeof review === "object" && !Array.isArray(review)
      ? review as Record<string, unknown>
      : null;
  }, [inspection?.anomaly_review, localAnomalyReview]);

  const pendingQuantityKeys = useMemo(() => new Set(pendingQuantities(sheetPayload)
    .map(item => `${item.row_index}:${item.col_index}`)), [sheetPayload]);

  useOrderWorkflowEffect19(runtime);

  const anomalyWarnings = useMemo(() => {
    const warnings = anomalyReview?.warnings;
    return Array.isArray(warnings)
      ? warnings.filter((item): item is SheetAnomalyWarning => Boolean(item && typeof item === "object"))
      : [];
  }, [anomalyReview]);

  const anomalyCellMap = useMemo(() => {
    const severityRank: Record<string, number> = { low: 1, medium: 2, high: 3 };
    const map = new Map<string, { warning: SheetAnomalyWarning; index: number }>();
    anomalyWarnings.forEach((warning, index) => {
      if (typeof warning.row_index !== "number" || typeof warning.col_index !== "number") return;
      const key = `${warning.row_index}:${warning.col_index}`;
      const current = map.get(key);
      const currentRank = current ? severityRank[String(current.warning.severity || "medium")] || 2 : 0;
      const nextRank = severityRank[String(warning.severity || "medium")] || 2;
      if (!current || nextRank >= currentRank) {
        map.set(key, { warning, index });
      }
    });
    return map;
  }, [anomalyWarnings]);

  const autoEditPatches = useMemo(() => (
    (sheetAutoEditResult?.patches || []).filter((patch): patch is SheetAutoEditPatch => (
      Boolean(patch)
      && typeof patch.row_index === "number"
      && typeof patch.col_index === "number"
      && String(patch.suggested_value || "").trim().length > 0
    ))
  ), [sheetAutoEditResult]);

  const autoEditCellMap = useMemo(() => {
    const map = new Map<string, { patch: SheetAutoEditPatch; index: number }>();
    autoEditPatches.forEach((patch, index) => {
      const key = `${patch.row_index}:${patch.col_index}`;
      if (!map.has(key)) {
        map.set(key, { patch, index });
      }
    });
    return map;
  }, [autoEditPatches]);

  const ocrOverlayItemMap = useMemo(() => {
    const map = new Map<string, OcrNumericCellItem>();
    for (const item of sheetPayload?.ocr_numeric_cell_items || []) {
      if (typeof item.target_row_index !== "number" || typeof item.target_col_index !== "number") continue;
      if (!classificationVisible(item.classification, ocrConfidenceDisplayMode)) continue;
      map.set(`${item.target_row_index}:${item.target_col_index}`, item);
    }
    return map;
  }, [ocrConfidenceDisplayMode, sheetPayload]);

  const targetCells = useMemo(
    () => (sheetPayload?.target_cell_map || []).filter((item) => (
      typeof item.target_row_index === "number"
      && typeof item.target_col_index === "number"
      && Array.isArray(item.bbox)
      && item.bbox.length === 4
      && item.bbox.every((value) => typeof value === "number" && Number.isFinite(value))
    )),
    [sheetPayload],
  );

  const targetCellMap = useMemo(() => {
    const map = new Map<string, TargetCellMapItem>();
    for (const item of targetCells) {
      map.set(`${item.target_row_index}:${item.target_col_index}`, item);
    }
    return map;
  }, [targetCells]);

  const focusedTargetCell = focusedSheetCell
    ? targetCellMap.get(`${focusedSheetCell.rowIndex}:${focusedSheetCell.colIndex}`) || null
    : null;

  const overlayCoordinateMax = useMemo(() => {
    const maxX = Math.max(
      overlayImageSize.naturalWidth || 0,
      ...targetCells.map((cell) => Number(cell.bbox?.[2] ?? 0)).filter(Number.isFinite),
    );
    const maxY = Math.max(
      overlayImageSize.naturalHeight || 0,
      ...targetCells.map((cell) => Number(cell.bbox?.[3] ?? 0)).filter(Number.isFinite),
    );
    return { x: maxX, y: maxY };
  }, [overlayImageSize.naturalHeight, overlayImageSize.naturalWidth, targetCells]);

  const overlayCoordinateTransform = useMemo(() => {
    if (!overlayImageSize.naturalWidth || !overlayImageSize.naturalHeight) {
      return null;
    }
    const targetCoordinatesExceedReviewCanvas =
      overlayCoordinateMax.x > overlayImageSize.naturalWidth
      || overlayCoordinateMax.y > overlayImageSize.naturalHeight;
    if (!targetCoordinatesExceedReviewCanvas) {
      return null;
    }
    const innerImageWidth = overlayImageSize.naturalWidth - HAKODATE_REVIEW_CANVAS.canvasXPadding;
    if (innerImageWidth <= 0) {
      return null;
    }
    const rawToReviewScale = innerImageWidth / HAKODATE_REVIEW_CANVAS.rectifiedCanvasWidth;
    const reviewHeaderHeight = overlayImageSize.naturalHeight - (HAKODATE_REVIEW_CANVAS.rectifiedCanvasHeight * rawToReviewScale);
    const offsetY = reviewHeaderHeight - HAKODATE_REVIEW_CANVAS.pastedImageYGap;
    if (!Number.isFinite(rawToReviewScale) || !Number.isFinite(offsetY) || rawToReviewScale <= 0) {
      return null;
    }
    const renderScaleX = overlayImageSize.width / overlayImageSize.naturalWidth;
    const renderScaleY = overlayImageSize.height / overlayImageSize.naturalHeight;
    return {
      offsetX: HAKODATE_REVIEW_CANVAS.pastedImageX,
      offsetY,
      rawToReviewScale,
      renderScaleX,
      renderScaleY,
    };
  }, [
    overlayCoordinateMax.x,
    overlayCoordinateMax.y,
    overlayImageSize.height,
    overlayImageSize.naturalHeight,
    overlayImageSize.naturalWidth,
    overlayImageSize.width,
  ]);

  const renderedTargetCells = targetCells
    .map((item) => ({ item, box: resolveTargetOverlayBox(item) }))
    .filter((entry): entry is { item: TargetCellMapItem; box: OverlayBox } => Boolean(entry.box));

  const sheetReviewItems = useMemo(() => {
    if (!sheetPayload) return [];
    return renderedTargetCells
      .map(({ item, box }) => {
        const rowIndex = item.target_row_index;
        const colIndex = item.target_col_index;
        const field = String(sheetPayload.fields?.[colIndex] || item.field || "").trim();
        const value = String(sheetPayload.rows?.[rowIndex]?.[colIndex] || "").trim();
        if (!value || isLockedSheetField(field)) return null;
        return { item, box, value, rowIndex, colIndex, field };
      })
      .filter((item): item is { item: TargetCellMapItem; box: OverlayBox; value: string; rowIndex: number; colIndex: number; field: string } => Boolean(item));
  }, [renderedTargetCells, sheetPayload]);

  const focusedTargetBox = resolveTargetOverlayBox(focusedTargetCell);

  const focusedField = focusedSheetCell ? String(sheetPayload?.fields?.[focusedSheetCell.colIndex] || "").trim() : "";

  const focusedFieldAliases = new Set(
    [
      focusedField,
      focusedField === "qty.placeholder_x" ? "post_menu.F" : "",
      focusedField === "remarks" ? "note" : "",
    ].filter(Boolean),
  );

  const focusedRowBox = focusedSheetCell
    ? unionOverlayBoxes(renderedTargetCells.filter((entry) => entry.item.target_row_index === focusedSheetCell.rowIndex))
    : null;

  const focusedColumnBox = focusedSheetCell && focusedFieldAliases.size
    ? unionOverlayBoxes(renderedTargetCells.filter((entry) => focusedFieldAliases.has(String(entry.item.field || "").trim())))
    : null;

  const resolvedLlmModel = llmProvider === "gemini"
    ? llmModelMode === "pro"
      ? "gemini-1.5-pro"
      : llmModelMode === "other"
        ? llmCustomModel.trim()
        : "gemini-1.5-flash"
    : "";

  useOrderWorkflowEffect20(runtime);

  useOrderWorkflowEffect21(runtime);

  useOrderWorkflowEffect22(runtime);

  useOrderWorkflowEffect23(runtime);

  useOrderWorkflowEffect24(runtime);

  useOrderWorkflowEffect25(runtime);

  useOrderWorkflowEffect26(runtime);

  useOrderWorkflowEffect27(runtime);

  useOrderWorkflowEffect28(runtime);

  useOrderWorkflowEffect29(runtime);

  useOrderWorkflowEffect30(runtime);

  useWorkflowContextEffect31(runtime);

  useOrderWorkflowEffect32(runtime);

  useOrderWorkflowEffect33(runtime);

  useOrderWorkflowEffect34(runtime);

  useOrderWorkflowEffect35(runtime);

  useOrderWorkflowEffect36(runtime);

  const recognitionDisplayCells = recognitionReviewMode === "adopt"
    ? recognitionReview?.cells.filter(image => recognitionReview.review_cells?.some(cell => cell.sheet_cell === image.cell)) ?? []
    : recognitionReview?.cells ?? [];

  const outputPreviewLabels: Record<OutputPreviewType, string> = {
    labels: "ラベルCSV",
    delivery: "納品書HTML",
    order_form_saved_sheet: "FAX読取シートExcel",
    aggregate: "総量CSV",
  };

  const quadImageSrc = quadReview?.image_png_base64 ? `data:image/png;base64,${quadReview.image_png_base64}` : "";

  const quadImageWidth = Number(quadReview?.image_size?.[0] || 2000);

  const quadImageHeight = Number(quadReview?.image_size?.[1] || 2800);

  const suggestedQuad = (
    (Array.isArray(quadReview?.suggested_quad_px) && quadReview?.suggested_quad_px?.length === 4)
      ? quadReview.suggested_quad_px
      : (Array.isArray(quadReview?.estimate?.refined_quad_px) ? quadReview?.estimate?.refined_quad_px : [])
  ) as number[][];

  const activeQuad = manualQuadMode ? manualQuadPoints : suggestedQuad;

  const quadPolylinePoints = Array.isArray(activeQuad)
    ? activeQuad.map((point) => `${Number(point?.[0] || 0)},${Number(point?.[1] || 0)}`).join(" ")
    : "";

  const headerAxisImageSrc = headerAxisReview?.image_png_base64 ? `data:image/png;base64,${headerAxisReview.image_png_base64}` : "";

  const headerAxisImageWidth = Number(headerAxisReview?.image_size?.[0] || 1400);

  const headerAxisImageHeight = Number(headerAxisReview?.image_size?.[1] || 360);

  const headerAxisCropX0 = Number(headerAxisReview?.crop_box?.[0] || 0);

  const headerAxisCropY0 = Number(headerAxisReview?.crop_box?.[1] || 0);

  const headerAxisYLevels = (Array.isArray(headerAxisReview?.y_levels) ? headerAxisReview?.y_levels : [])
    .map((value) => Number(value))
    .filter(Number.isFinite);

  const headerAxisDisplayYLevels = headerAxisYLevels.length
    ? headerAxisYLevels
    : [headerAxisCropY0 + headerAxisImageHeight * 0.35, headerAxisCropY0 + headerAxisImageHeight * 0.7];

  const headerAxisExpectedCount = getHeaderAxisExpectedCount();

  const headerAxisCountWarning = headerAxisExpectedCount > 0 && headerAxisXs.length !== headerAxisExpectedCount
    ? `ヘッダー縦軸の本数がテンプレート期待値と一致していません。期待 ${headerAxisExpectedCount} 本 / 現在 ${headerAxisXs.length} 本。`
    : "";

  const rowAxisImageSrc = rowAxisReview?.image_png_base64 ? `data:image/png;base64,${rowAxisReview.image_png_base64}` : "";

  const rowAxisImageWidth = Number(rowAxisReview?.image_size?.[0] || 1400);

  const rowAxisImageHeight = Number(rowAxisReview?.image_size?.[1] || 2200);

  const rowAxisQuality = rowAxisReview?.row_height_quality || null;

  const rowAxisWarning = rowAxisQuality?.manual_review_required
    ? `行の縦幅に外れ値があります。外れ値 ${rowAxisQuality.outlier_count ?? 0} 件 / 中央値 ${rowAxisQuality.median_height ?? "-"}px。行推定を手動確認してください。`
    : "";

  const currentFaxVersion = orderDetail?.current_version || null;

  const faxVersionCount = Number(orderDetail?.version_count || orderDetail?.versions?.length || 0);

  const faxVersionLabel = currentFaxVersion?.version_no
    ? `v${currentFaxVersion.version_no}${faxVersionCount ? ` / ${faxVersionCount}版` : ""}`
    : "-";

  const selectedFaxVersionLabel = selectedDocumentVersion?.version_no
    ? `FAX v${selectedDocumentVersion.version_no}${selectedDocumentVersion.is_current ? " (現行)" : ""}`
    : "現行FAX";

  const workflowInputReady = Boolean(workflow && workflow.order_id === orderId && workflowRevisionTokenFromRead(workflow));

  return { router, orderId, activeOrderIdRef, workflow, setWorkflow, ocrResetPrompt, setOcrResetPrompt, workflowJobRef, orderDetail, setOrderDetail, faxHistoryLoading, setFaxHistoryLoading, faxHistoryRequestRef, faxHistoryAbortRef, ocrResults, setOcrResults, ocrHistoryBeforeId, setOcrHistoryBeforeId, ocrHistoryLoading, setOcrHistoryLoading, ocrHistoryRequestRef, ocrHistoryAbortRef, inspection, setInspection, rawInspection, setRawInspection, ocrCompletionRefreshRef, ocrDetailRequestRef, ocrDetailAbortRef, rawInspectionRequestRef, rawInspectionAbortRef, rawInspectionOpenRef, rawInspectionJson, contextForm, setContextForm, weekDraft, setWeekDraft, weekOptions, setWeekOptions, weekOptionsLoading, setWeekOptionsLoading, weekOptionsError, setWeekOptionsError, facilityOptions, setFacilityOptions, facilityOptionsLoading, setFacilityOptionsLoading, facilityOptionsError, setFacilityOptionsError, facilityTemplateStatus, setFacilityTemplateStatus, facilityResolvedConfig, setFacilityResolvedConfig, facilityTemplateColumns, setFacilityTemplateColumns, facilityTemplateColumnDraft, setFacilityTemplateColumnDraft, facilityTemplateMessage, setFacilityTemplateMessage, facilityTemplateSaving, setFacilityTemplateSaving, showFacilityTemplateEditor, setShowFacilityTemplateEditor, facilityTemplateSwapLeft, setFacilityTemplateSwapLeft, facilityTemplateSwapRight, setFacilityTemplateSwapRight, expandedCellCopyMode, setExpandedCellCopyMode, expandedCellCopySaving, setExpandedCellCopySaving, showExceptionRange, setShowExceptionRange, customWeekRangeStart, setCustomWeekRangeStart, customWeekRangeEnd, setCustomWeekRangeEnd, sheetJson, setSheetJson, sheetJsonStale, setSheetJsonStale, sheetPayload, setSheetPayloadState, visibleStep, setVisibleStep, visibleStepReady, setVisibleStepReady, leavingAfterConfirmRef, displayEpoch, setDisplayEpoch, displayLoading, setDisplayLoading, displayRequestRef, displayReadyRef, initialDisplayReadRef, summaryDocumentRef, storedQuadReview, setQuadReview, quadReviewLoading, setQuadReviewLoading, quadReviewMessage, setQuadReviewMessage, manualQuadMode, setManualQuadMode, manualQuadPoints, setManualQuadPoints, faxRotation, setFaxRotation, storedHeaderAxisReview, setHeaderAxisReview, headerAxisLoading, setHeaderAxisLoading, headerAxisMessage, setHeaderAxisMessage, headerAxisXs, setHeaderAxisXs, draggingHeaderAxisIndex, setDraggingHeaderAxisIndex, headerAxisTimeoutSeconds, setHeaderAxisTimeoutSeconds, selectedHeaderAxisIndex, setSelectedHeaderAxisIndex, headerAxisAddMode, setHeaderAxisAddMode, storedRowAxisReview, setRowAxisReview, rowAxisLoading, setRowAxisLoading, rowAxisMessage, setRowAxisMessage, rowAxisYs, setRowAxisYs, rowDayBoundaries, setRowDayBoundaries, recognitionReview, setRecognitionReview, recognitionValues, setRecognitionValues, recognitionReviewMode, setRecognitionReviewMode, draggingRowAxisIndex, setDraggingRowAxisIndex, selectedRowAxisIndex, setSelectedRowAxisIndex, rowAxisAddMode, setRowAxisAddMode, storedPdfUrl, setPdfUrl, pdfError, setPdfError, selectedDocumentId, setSelectedDocumentIdState, busy, setBusyState, busyGenerationRef, quadContextGenerationRef, quadReadGenerationRef, quadCommandGenerationRef, quadAliveRef, quadBusyOwnerRef, busyActionRef, setBusy, setSelectedDocumentId, message, setMessage, error, setError, sheetConflict, setSheetConflict, quantityOutputBlocked, setQuantityOutputBlocked, quantityJumpRef, step3LayoutMode, setStep3LayoutMode, ocrPreviewMode, setOcrPreviewMode, preSaveChecks, setPreSaveChecks, preSaveStatus, setPreSaveStatus, focusedSheetCell, setFocusedSheetCell, sheetPayloadRef, setSheetPayload, pendingSheetCellEditsRef, sheetDirtyRef, unsavedSessionRef, sheetEditGenerationRef, refreshGenerationRef, workflowRevisionRef, selectedOcrResultRef, workflowEditorVersionsRef, sheetDirty, setSheetDirty, ocrConfidenceDisplayMode, setOcrConfidenceDisplayMode, sheetAutoEditResult, setSheetAutoEditResult, localAnomalyReview, setLocalAnomalyReview, selectedAutoEditIndex, setSelectedAutoEditIndex, selectedAnomalyIndex, setSelectedAnomalyIndex, columnFillTarget, setColumnFillTarget, columnFillValue, setColumnFillValue, swapLeftColumn, setSwapLeftColumn, swapRightColumn, setSwapRightColumn, ocrRunMode, setOcrRunMode, llmProvider, setLlmProvider, llmPromptPreset, setLlmPromptPreset, llmModelMode, setLlmModelMode, llmCustomModel, setLlmCustomModel, ocrPrompt, setOcrPrompt, downloadMessage, setDownloadMessage, outputPreview, setOutputPreview, outputPreviewMessage, setOutputPreviewMessage, outputPreviewLoading, setOutputPreviewLoading, overlayImageSize, setOverlayImageSize, overlayImageRef, sheetAutoEditPollRef, sheetAutoEditJobInputRef, selectedOcr, documentVersionOptions, currentDocumentId, effectiveSelectedDocumentId, effectiveFaxRotation, quadContextRef, quadSourceRef, quadAuth, workingInputGenerationRef, pageOperationGenerationRef, facilitySaveGenerationRef, copySaveGenerationRef, facilityReadGenerationRef, capturePageOwner, ownsPageContext, ownsPageInput, outputGenerationsRef, outputEditorSignature, captureActionInput, ownsActionInput, captureOutputInput, outputOwnersRef, ownsOutputInput, retireOutput, beginOutput, ownsOutputPopup, captureOutputPopup, pdfSourceOwnerRef, recognitionReviewOwnerRef, pdfUrl, renderedInputGeneration, axisReadGenerationRef, captureAxisOwner, ownsAxisInput, axisSourceRef, captureQuadOwner, ownsQuadContext, ownsQuadInput, quadSource, quadReview, headerAxisReview, rowAxisReview, selectedDocumentVersion, invalidateSheetPreSaveChecks, markSheetDirty, markSheetJsonStale, markSheetClean, editorVersion, hasDirtyWorkflowEditor, hasUnsavedWorkflowInput, navigation, confirmWorkflowReplacement, beginWorkflowEditorEdit, finishWorkflowEditorEdit, adoptReadWorkflow, canAdoptReadEditorInput, captureWorkflowInputVersion, workflowMutationConfig, workflowFromMutationResponse, adoptOwnWorkflowCommandResponse, createActionBoundary, executeWorkflowMutation, executeSheetValidation, discardSheetDraft, retireReplacedWorkflowInput, applyPreSaveState, selectedOcrSheetReviewBaseUrl, selectedOcrOverlayUrl, step3SheetReviewImageUrl, step3PreviewImageUrl, step3PreviewPdfUrl, canRenderSheetReviewValues, effectiveAnomalyReviewConfirmed, effectiveSheetReviewConfirmed, canSaveSheet, getHeaderAxisTimeoutMs, getHeaderAxisExpectedCount, selectedWeekValue, contextSuggestion, selectedWeekRange, effectiveWeekStart, effectiveWeekEnd, contextFacilityResolution, contextReady, workflowContextConfirmed, facilityConfigReadKey, facilityConfigReadKeyRef, facilitySaveReadOwnerRef, facilityConfigLoadedKey, setFacilityConfigLoadedKey, workflowBlockers, menuAmountResolution, menuAmountBlocker, menuAmountUnresolved, nativeStatusOwner, commonJobStatus, quantityContentEditable, ocrBindingError, ocrJobErrorMessage, ocrJobRecoveryAction, geometryReviewStep, geometryReviewPending, visibleWorkflowBlockers, recognitionReviewPending, currentStateLabel, canReviewQuad, quadReviewRequired, stepLabels, ocrPrerequisiteBlockers, selectedFacility, workflowFacilityOption, workflowFacilityLabel, contextFacilityLabel, facilityTemplateMissing, facilityTemplateDirty, facilityTemplateQuantitySummary, facilityTemplateColumnsUnresolved, facilityTemplateReadyForOcr, quantityColumnOptions, bagRows, bagSummaryRows, bagSummaryGroups, anomalyReview, pendingQuantityKeys, jumpToQuantityReview, anomalyWarnings, anomalyCellMap, autoEditPatches, autoEditCellMap, ocrOverlayItemMap, targetCells, targetCellMap, focusedTargetCell, overlayCoordinateMax, overlayCoordinateTransform, resolveTargetOverlayBox, renderedTargetCells, sheetReviewItems, focusedTargetBox, focusedField, focusedFieldAliases, focusedRowBox, focusedColumnBox, resolvedLlmModel, applyWeekValue, applyCanonicalFacilityContext, applyContextSuggestion, refreshAll, loadFaxHistoryPage, loadOcrHistoryPage, loadOcrResultDetail, loadRawInspection, loadFacilityTemplateStatus, runAction, loadRecognitionReview, saveRecognitionReview, openRecognitionResume, loadRecognitionAcceptance, acceptRecognitionReview, recognitionDisplayCells, canEditRecognitionReview, beginRecognitionEdit, closeRecognitionReview, confirmContext, updateFacilityTemplateColumn, applyFacilityTemplateColumnSwap, applySelectedFacilityTemplateColumnSwap, appendFacilityTemplateColumn, deleteFacilityTemplateColumn, saveFacilityTemplateColumns, updateExpandedCellCopyMode, applyCustomWeekRange, loadQuadReview, saveQuadAndRerun, loadAxisReview, saveAxisAndRerun, loadHeaderAxisReview, saveHeaderAxisAndRerun, loadRowAxisReview, saveRowAxisAndRerun, handleQuadImageClick, headerAxisPointerToCanvasX, moveHeaderAxis, normalizeHeaderAxisXs, addHeaderAxisAt, deleteSelectedHeaderAxis, resetHeaderAxisXs, handleHeaderAxisPointerMove, handleHeaderAxisCanvasClick, rowAxisPointerToCanvasY, normalizeRowAxisYs, moveRowAxis, addRowAxisAt, deleteSelectedRowAxis, resetRowAxisYs, handleRowAxisPointerMove, handleRowAxisCanvasClick, runOcr, selectOcr, deleteOcr, resetOcrSelection, confirmOcrReset, restoreOcrSelection, generateSheetFromSelectedOcr, getSheetPayloadForAction, refreshSheetJsonForDetails, flushPendingSheetCellEdits, updateSheetCell, focusSheetInput, confirmQuantityBlank, handleSheetInputKeyDown, selectAnomalyWarning, selectAutoEditPatch, fillQuantityColumn, swapQuantityColumns, applyVisibleOcrSuggestions, readOwnedSheetJob, acceptSheetJobStatus, readSheetConflict, settleOwnedSheetJob, pollSheetAutoEditJob, proposeSheetAutoEdit, applySheetAutoEditPatches, applySingleSheetAutoEditPatch, dismissSingleSheetAutoEditPatch, applyAnomalyCorrections, applySingleAnomalyCorrection, dismissSingleAnomalyWarning, saveSheet, runBagging, runAnomalyReview, showSheetReview, finalConfirm, extractFilename, openOutput, openHtmlOutput, outputPreviewLabels, loadOutputPreview, quadImageSrc, quadImageWidth, quadImageHeight, suggestedQuad, activeQuad, quadPolylinePoints, headerAxisImageSrc, headerAxisImageWidth, headerAxisImageHeight, headerAxisCropX0, headerAxisCropY0, headerAxisYLevels, headerAxisDisplayYLevels, headerAxisExpectedCount, headerAxisCountWarning, rowAxisImageSrc, rowAxisImageWidth, rowAxisImageHeight, rowAxisQuality, rowAxisWarning, currentFaxVersion, faxVersionCount, faxVersionLabel, selectedFaxVersionLabel, workflowInputReady, recognitionReviewReason };

}
