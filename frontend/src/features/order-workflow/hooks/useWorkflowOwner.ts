import { useRouter } from "next/router";
import { type KeyboardEvent, type MouseEvent, useEffect, useMemo, useRef, useState } from "react";
import type { WorkflowV2, OrderVersion, OrderDetail, PreSaveChecks, PreSaveStatus, QuadReviewPayload, HeaderAxisReviewPayload, RecognitionReviewPayload, RowAxisReviewPayload, FacilitySuggestionCandidate, ContextSuggestion, OcrResult, InspectionPayload, SheetPayload, OcrNumericCellItem, SheetAutoEditPatch, SheetAutoEditResult, SheetAnomalyWarning, TargetCellMapItem, OverlayBox, ConfidenceDisplayMode, Step3LayoutMode, OcrPreviewMode, OcrRunMode, OutputPreviewType, OutputPreview, LlmPromptPreset, FacilityOption, FacilityTemplateStatus, ExpandedCellCopyMode, FacilityTemplateColumn, WeekOption, WorkflowRevisionToken } from "../../../features/orders/workflowTypes";
import { apiClient, hasActiveSessionAuthHeader } from "../../../services/apiClient";
import { browserSessionKey, subscribeBrowserSession } from "../../../services/browserSession";
import { emptyContext, defaultSheet, DEFAULT_HEADER_AXIS_REQUEST_TIMEOUT_MS, WORKFLOW_READ_PENDING_MESSAGE, CANONICAL_SOURCE_READ_TIMEOUT_MS, MAX_HEADER_AXIS_REQUEST_TIMEOUT_MS, MIN_HEADER_AXIS_REQUEST_TIMEOUT_MS, baseStepLabels, HAKODATE_REVIEW_CANVAS, AI_REVIEW_REQUEST_TIMEOUT_MS, recognitionReviewReason } from "../constants";
import { resolveCanonicalFacility, canonicalFacilityResolutionMessage, isPositiveWorkflowRevision, sameRecordedValue, sameQuadOverrideSource, workflowRevisionTokenFromRead } from "../../../features/orders/workflowContracts";
import { useH1LeaveGuard } from "../../../hooks/useH1LeaveGuard";
import type { WorkflowRuntime, ActionAdoption } from "../runtime";

export function useWorkflowOwner(runtime: WorkflowRuntime) {

  const router = useRouter();
  const orderId = router.isReady && typeof router.query.id === "string" && router.query.id !== "[id]"
    ? router.query.id : "";
  const activeOrderIdRef = useRef(orderId);
  activeOrderIdRef.current = orderId;
  const leavingAfterConfirmRef = useRef(false);
  const [busy, setBusyState] = useState<string>("");
  const busyGenerationRef = useRef(0);
  const quadContextGenerationRef = useRef(0), quadReadGenerationRef = useRef(0), quadCommandGenerationRef = useRef(0);
  const quadAliveRef = useRef(false), quadBusyOwnerRef = useRef<number | null>(null);
  const busyActionRef = useRef("");
  const [message, setMessage] = useState<string>("");
  const [error, setError] = useState<string>("");
  const unsavedSessionRef = useRef<string | null>(null);
  const workflowRevisionRef = useRef<WorkflowRevisionToken | null>(null);
  const selectedOcrResultRef = useRef<WorkflowV2["selected_ocr_result_id"] | undefined>(undefined);
  const workflowEditorVersionsRef = useRef<Record<string, { dirty: boolean; generation: number; baseRevision: number | null; baseIsBootstrap: boolean }>>({});
  const invokeSetBusy = ((...args: any[]) => {
        const setBusy = (value:string) => { ++busyGenerationRef.current; busyActionRef.current = value; setBusyState(value); };
    return setBusy(...args as Parameters<typeof setBusy>);
  }) as WorkflowRuntime["setBusy"];

  const invokeQuadAuth = ((...args: any[]) => {
        const quadAuth = () => hasActiveSessionAuthHeader() ? browserSessionKey() : null;
    return quadAuth(...args as Parameters<typeof quadAuth>);
  }) as WorkflowRuntime["quadAuth"];

  const invokeCapturePageOwner = ((...args: any[]) => {
    const { effectiveSelectedDocumentId, quadAuth, workingInputGenerationRef } = runtime;
    const capturePageOwner = () => ({
    context:{orderId,documentId:effectiveSelectedDocumentId,route:router.asPath}, generation:quadContextGenerationRef.current,
    auth:quadAuth(), inputGeneration:workingInputGenerationRef.current,
  });
    return capturePageOwner(...args as Parameters<typeof capturePageOwner>);
  }) as WorkflowRuntime["capturePageOwner"];

  const invokeOwnsPageContext = ((...args: any[]) => {
    const { quadContextRef, quadAuth, capturePageOwner } = runtime;
    const ownsPageContext = (own:ReturnType<typeof capturePageOwner>) => quadAliveRef.current
    && Boolean(own.context.orderId)
    && own.auth!==null && own.auth===quadAuth() && own.generation===quadContextGenerationRef.current
    && own.context.orderId===quadContextRef.current.orderId && own.context.documentId===quadContextRef.current.documentId
    && own.context.route===quadContextRef.current.route;
    return ownsPageContext(...args as Parameters<typeof ownsPageContext>);
  }) as WorkflowRuntime["ownsPageContext"];

  const invokeOwnsPageInput = ((...args: any[]) => {
    const { workingInputGenerationRef, capturePageOwner, ownsPageContext } = runtime;
    const ownsPageInput = (own:ReturnType<typeof capturePageOwner>) => ownsPageContext(own)
    && own.inputGeneration===workingInputGenerationRef.current;
    return ownsPageInput(...args as Parameters<typeof ownsPageInput>);
  }) as WorkflowRuntime["ownsPageInput"];

  const invokeEditorVersion = ((...args: any[]) => {
        const editorVersion = (editor: string) => {
    if (!workflowEditorVersionsRef.current[editor]) {
      workflowEditorVersionsRef.current[editor] = { dirty: false, generation: 0, baseRevision: null, baseIsBootstrap: false };
    }
    return workflowEditorVersionsRef.current[editor];
  };
    return editorVersion(...args as Parameters<typeof editorVersion>);
  }) as WorkflowRuntime["editorVersion"];

  const invokeHasDirtyWorkflowEditor = ((...args: any[]) => {
        const hasDirtyWorkflowEditor = () => Object.values(workflowEditorVersionsRef.current).some((entry) => entry.dirty);
    return hasDirtyWorkflowEditor(...args as Parameters<typeof hasDirtyWorkflowEditor>);
  }) as WorkflowRuntime["hasDirtyWorkflowEditor"];

  const invokeHasUnsavedWorkflowInput = ((...args: any[]) => {
    const { pendingSheetCellEditsRef, sheetDirtyRef } = runtime;
    const hasUnsavedWorkflowInput = (preservedEditor?: string) => (
    preservedEditor !== "sheet" && (sheetDirtyRef.current || pendingSheetCellEditsRef.current.size > 0)
  ) || Object.entries(workflowEditorVersionsRef.current).some(([editor, entry]) => editor !== preservedEditor && entry.dirty);
    return hasUnsavedWorkflowInput(...args as Parameters<typeof hasUnsavedWorkflowInput>);
  }) as WorkflowRuntime["hasUnsavedWorkflowInput"];

  const invokeConfirmWorkflowReplacement = ((...args: any[]) => {
    const { hasUnsavedWorkflowInput } = runtime;
    const confirmWorkflowReplacement = (preservedEditor?: string) => !hasUnsavedWorkflowInput(preservedEditor)
    || window.confirm("未保存の変更を破棄して処理を続けますか？");
    return confirmWorkflowReplacement(...args as Parameters<typeof confirmWorkflowReplacement>);
  }) as WorkflowRuntime["confirmWorkflowReplacement"];

  const invokeBeginWorkflowEditorEdit = ((...args: any[]) => {
    const { setQuadReviewLoading, quadAuth, workingInputGenerationRef, retireOutput, editorVersion } = runtime;
    const beginWorkflowEditorEdit = (editor: string, command = false) => {
    if (workflowRevisionRef.current === null) throw new Error(WORKFLOW_READ_PENDING_MESSAGE);
    retireOutput("download"); retireOutput("preview");
    if (!command) {
      ++workingInputGenerationRef.current;
      unsavedSessionRef.current = quadAuth();
    }
    if (editor==="quad") { ++quadReadGenerationRef.current; setQuadReviewLoading(false); }
    const current = editorVersion(editor);
    if (!current.dirty) {
      current.baseRevision = workflowRevisionRef.current?.revision ?? null;
      current.baseIsBootstrap = Boolean(workflowRevisionRef.current?.bootstrap);
    }
    current.dirty = true;
    current.generation += 1;
  };
    return beginWorkflowEditorEdit(...args as Parameters<typeof beginWorkflowEditorEdit>);
  }) as WorkflowRuntime["beginWorkflowEditorEdit"];

  const invokeFinishWorkflowEditorEdit = ((...args: any[]) => {
    const { editorVersion } = runtime;
    const finishWorkflowEditorEdit = (editor: string) => {
    const current = editorVersion(editor);
    current.dirty = false;
    current.baseRevision = null;
    current.baseIsBootstrap = false;
  };
    return finishWorkflowEditorEdit(...args as Parameters<typeof finishWorkflowEditorEdit>);
  }) as WorkflowRuntime["finishWorkflowEditorEdit"];

  const invokeCanAdoptReadEditorInput = ((...args: any[]) => {
    const { editorVersion } = runtime;
    const canAdoptReadEditorInput = (editor: string) => !editorVersion(editor).dirty;
    return canAdoptReadEditorInput(...args as Parameters<typeof canAdoptReadEditorInput>);
  }) as WorkflowRuntime["canAdoptReadEditorInput"];

  const invokeCaptureWorkflowInputVersion = ((...args: any[]) => {
    const { sheetEditGenerationRef, pageOperationGenerationRef, capturePageOwner, editorVersion } = runtime;
    const captureWorkflowInputVersion = (editor: string) => {
    const current = editorVersion(editor);
    return {
      editor,
      orderId: activeOrderIdRef.current,
      editGeneration: sheetEditGenerationRef.current,
      editorGeneration: current.generation,
      revision: current.baseRevision,
      bootstrap: current.baseIsBootstrap,
      owner: capturePageOwner(),
      operationGeneration: pageOperationGenerationRef.current,
      busyGeneration: busyGenerationRef.current,
    };
  };
    return captureWorkflowInputVersion(...args as Parameters<typeof captureWorkflowInputVersion>);
  }) as WorkflowRuntime["captureWorkflowInputVersion"];

  const invokeWorkflowMutationConfig = ((...args: any[]) => {
    const { pageOperationGenerationRef, ownsPageInput, captureWorkflowInputVersion } = runtime;
    const workflowMutationConfig = (
    captured: ReturnType<typeof captureWorkflowInputVersion>,
    config: any = {},
  ) => {
    const revision = captured.revision;
    if (!ownsPageInput(captured.owner) || captured.operationGeneration!==pageOperationGenerationRef.current
      || captured.busyGeneration!==busyGenerationRef.current) {
      throw new Error("注文・PDF・認証または入力が変更されました。元の操作は送信していません。");
    }
    if (
      workflowRevisionRef.current === null
      || (!isPositiveWorkflowRevision(revision) && !(revision === 0 && captured.bootstrap))
    ) {
      throw new Error("workflow revision を取得できません。再読込してから操作してください。");
    }
    const headers = (config.headers && typeof config.headers === "object") ? config.headers as Record<string, string> : {};
    return { timeout: CANONICAL_SOURCE_READ_TIMEOUT_MS, ...config, headers: { ...headers, "If-Match": `"${revision}"` } };
  };
    return workflowMutationConfig(...args as Parameters<typeof workflowMutationConfig>);
  }) as WorkflowRuntime["workflowMutationConfig"];

  const invokeWorkflowFromMutationResponse = ((...args: any[]) => {
    const { workflow } = runtime;
    const workflowFromMutationResponse = (data: unknown): WorkflowV2 | null => {
    if (!data || typeof data !== "object") return null;
    const candidate = Object.prototype.hasOwnProperty.call(data,"workflow") ? (data as { workflow?: unknown }).workflow : data;
    return candidate && typeof candidate === "object" ? candidate as WorkflowV2 : null;
  };
    return workflowFromMutationResponse(...args as Parameters<typeof workflowFromMutationResponse>);
  }) as WorkflowRuntime["workflowFromMutationResponse"];

  const invokeAdoptOwnWorkflowCommandResponse = ((...args: any[]) => {
    const { sheetEditGenerationRef, pageOperationGenerationRef, ownsPageInput, editorVersion, adoptReadWorkflow, captureWorkflowInputVersion, workflowFromMutationResponse } = runtime;
    const adoptOwnWorkflowCommandResponse = (
    response: unknown,
    captured: ReturnType<typeof captureWorkflowInputVersion>,
  ) => {
    const current = editorVersion(captured.editor);
    if (
      (isPositiveWorkflowRevision(captured.revision) || (captured.revision === 0 && captured.bootstrap))
      && captured.orderId === activeOrderIdRef.current
      && captured.editGeneration === sheetEditGenerationRef.current
      && captured.editorGeneration === current.generation
      && captured.revision === current.baseRevision
      && captured.bootstrap === current.baseIsBootstrap
      && ownsPageInput(captured.owner)
      && captured.operationGeneration===pageOperationGenerationRef.current
      && captured.busyGeneration===busyGenerationRef.current
    ) {
      const nextWorkflow = workflowFromMutationResponse(response);
      const nextRevision = nextWorkflow?.revision;
      if (nextWorkflow?.order_id!==captured.orderId || !isPositiveWorkflowRevision(nextRevision)
        || nextRevision<=captured.revision!) {
        throw new Error("workflow command の応答 revision を取得できません。再読込してから操作してください。");
      }
      adoptReadWorkflow(nextWorkflow);
      current.baseRevision = nextRevision;
      current.baseIsBootstrap = false;
      return true;
    }
    return false;
  };
    return adoptOwnWorkflowCommandResponse(...args as Parameters<typeof adoptOwnWorkflowCommandResponse>);
  }) as WorkflowRuntime["adoptOwnWorkflowCommandResponse"];

  const invokeCreateActionBoundary = ((...args: any[]) => {
    const { captureActionInput, ownsActionInput } = runtime;
    const createActionBoundary = (operationCurrent: () => boolean, continuationCurrent: () => boolean) => {
    let input = captureActionInput();
    const current = () => operationCurrent() && ownsActionInput(input);
    const assertCurrent = () => {
      if (!current()) throw new Error("注文・PDF・認証または入力が変更されました。元の操作の応答は採用していません。");
    };
    // Only a checked synchronous publication may advance this operation's input lease.
    const adopt: ActionAdoption = (publish) => {
      assertCurrent();
      const result = publish();
      input = captureActionInput();
      return result;
    };
    const captureContinuation = () => {
      assertCurrent();
      const captured = input;
      // Background jobs retain the action owner, not its intentionally released busy lease.
      return () => continuationCurrent() && ownsActionInput(captured);
    };
    return { current, assertCurrent, adopt, captureContinuation };
  };
    return createActionBoundary(...args as Parameters<typeof createActionBoundary>);
  }) as WorkflowRuntime["createActionBoundary"];

  const invokeExecuteWorkflowMutation = ((...args: any[]) => {
    const { workflow, sheetPayloadRef, sheetDirtyRef, sheetEditGenerationRef, pageOperationGenerationRef, ownsPageInput, editorVersion, beginWorkflowEditorEdit, finishWorkflowEditorEdit, captureWorkflowInputVersion, workflowMutationConfig, workflowFromMutationResponse, adoptOwnWorkflowCommandResponse, retireReplacedWorkflowInput } = runtime;
    const executeWorkflowMutation = async <T extends { data: unknown }>(
    editor: string,
    request: (config: ReturnType<typeof workflowMutationConfig>) => Promise<T>,
    adopt: ActionAdoption,
  ) => {
    // Only this command preserves the saved source of an already dirty sheet.
    const preservedSheet = editor === "expandedCellCopy" && sheetDirtyRef.current
      && workflow?.saved_sheet_id && workflow.selected_ocr_result_id && workflow.template_version_id
      && sheetPayloadRef.current?.base_evidence_run_id === workflow.selected_ocr_result_id
      && sheetPayloadRef.current?.template_version_id === workflow.template_version_id
      ? {input: captureWorkflowInputVersion("sheet"), source: {
          saved_sheet_id: workflow.saved_sheet_id, selected_ocr_result_id: workflow.selected_ocr_result_id,
          template_version_id: workflow.template_version_id,
        }} : null;
    const captured = adopt(() => {
      beginWorkflowEditorEdit(editor, true);
      return captureWorkflowInputVersion(editor);
    });
    if (!ownsPageInput(captured.owner)) throw new Error("注文・PDF・認証または入力が変更されました。");
    let response: T;
    try {
      response = await request(workflowMutationConfig(captured));
    } catch (error: any) {
      const detail = error?.response?.data?.detail;
      if (detail?.error && detail.error !== "workflow_revision_conflict"
          && detail.workflow?.revision === captured.revision! + 1) {
        adopt(() => { adoptOwnWorkflowCommandResponse(detail.workflow, captured); });
      }
      // Output commands have no editable draft to keep pinned to a rejected revision.
      if (editor === "bagging" || editor === "finalConfirm") adopt(() => finishWorkflowEditorEdit(editor));
      throw error;
    }
    adopt(() => {
      const priorRevision = workflowRevisionRef.current?.revision;
      if (!adoptOwnWorkflowCommandResponse(response.data, captured)) {
        throw new Error("workflow command の処理中に注文または入力が変更されました。再読込してから操作してください。");
      }
      if (["ocrRun", "ocrSelection", "ocrDelete", "ocrReset", "ocrRestore", "templateColumns"].includes(editor)) {
        retireReplacedWorkflowInput(editor);
      }
      if (preservedSheet) {
        const sheetEditor = editorVersion("sheet");
        const input = preservedSheet.input;
        const next = workflowFromMutationResponse(response.data)!;
        if (priorRevision === captured.revision && input.revision === captured.revision
          && sheetEditor.dirty && sheetDirtyRef.current && ownsPageInput(input.owner)
          && input.orderId === captured.orderId && input.editGeneration === sheetEditGenerationRef.current
          && input.editorGeneration === sheetEditor.generation && input.revision === sheetEditor.baseRevision
          && input.bootstrap === sheetEditor.baseIsBootstrap
          && input.operationGeneration === pageOperationGenerationRef.current
          && input.busyGeneration === busyGenerationRef.current
          && next.saved_sheet_id === preservedSheet.source.saved_sheet_id
          && next.selected_ocr_result_id === preservedSheet.source.selected_ocr_result_id
          && next.template_version_id === preservedSheet.source.template_version_id
          && sheetPayloadRef.current?.base_evidence_run_id === preservedSheet.source.selected_ocr_result_id
          && sheetPayloadRef.current?.template_version_id === preservedSheet.source.template_version_id) {
          sheetEditor.baseRevision = next.revision!;
          sheetEditor.baseIsBootstrap = false;
        }
      }
      finishWorkflowEditorEdit(editor);
    });
    return response;
  };
    return executeWorkflowMutation(...args as Parameters<typeof executeWorkflowMutation>);
  }) as WorkflowRuntime["executeWorkflowMutation"];

  const invokeRetireReplacedWorkflowInput = ((...args: any[]) => {
    const { setQuadReview, setManualQuadMode, setManualQuadPoints, setHeaderAxisReview, setHeaderAxisXs, setRowAxisReview, setRowAxisYs, setRecognitionReview, setRecognitionValues, setSheetAutoEditResult, setLocalAnomalyReview, setSelectedAutoEditIndex, setSelectedAnomalyIndex, quadSourceRef, axisSourceRef, finishWorkflowEditorEdit, discardSheetDraft } = runtime;
    const retireReplacedWorkflowInput = (preservedEditor: string) => {
    discardSheetDraft();
    for (const editor of Object.keys(workflowEditorVersionsRef.current)) {
      if (editor !== preservedEditor) finishWorkflowEditorEdit(editor);
    }
    if (preservedEditor !== "recognition") { setRecognitionReview(null); setRecognitionValues({}); }
    if (preservedEditor !== "quad") {
      quadSourceRef.current = null; setQuadReview(null); setManualQuadPoints([]); setManualQuadMode(false);
    }
    for (const axis of ["header", "row"] as const) {
      if (preservedEditor === axis) continue;
      delete axisSourceRef.current[axis];
      if (axis === "header") { setHeaderAxisReview(null); setHeaderAxisXs([]); }
      else { setRowAxisReview(null); setRowAxisYs([]); }
    }
    setSheetAutoEditResult(null); setLocalAnomalyReview(null);
    setSelectedAutoEditIndex(null); setSelectedAnomalyIndex(null);
  };
    return retireReplacedWorkflowInput(...args as Parameters<typeof retireReplacedWorkflowInput>);
  }) as WorkflowRuntime["retireReplacedWorkflowInput"];

  const [selectedDocumentId, setSelectedDocumentIdState] = useState<string>("");
const invokeSetSelectedDocumentId = ((...args: any[]) => {
    const { quadContextGenerationRef, quadReadGenerationRef, quadCommandGenerationRef, retireOutput } = runtime;
    const setSelectedDocumentId = (value:string) => {
    retireOutput("download"); retireOutput("preview");
    ++quadContextGenerationRef.current; ++quadReadGenerationRef.current; ++quadCommandGenerationRef.current;
    setSelectedDocumentIdState(value);
  };
    return setSelectedDocumentId(...args as Parameters<typeof setSelectedDocumentId>);
  }) as WorkflowRuntime["setSelectedDocumentId"];
return { selectedDocumentId, setSelectedDocumentIdState, setSelectedDocumentId: invokeSetSelectedDocumentId, router, orderId, activeOrderIdRef, leavingAfterConfirmRef, busy, setBusyState, busyGenerationRef, quadContextGenerationRef, quadReadGenerationRef, quadCommandGenerationRef, quadAliveRef, quadBusyOwnerRef, busyActionRef, message, setMessage, error, setError, unsavedSessionRef, workflowRevisionRef, selectedOcrResultRef, workflowEditorVersionsRef, setBusy: invokeSetBusy, quadAuth: invokeQuadAuth, capturePageOwner: invokeCapturePageOwner, ownsPageContext: invokeOwnsPageContext, ownsPageInput: invokeOwnsPageInput, editorVersion: invokeEditorVersion, hasDirtyWorkflowEditor: invokeHasDirtyWorkflowEditor, hasUnsavedWorkflowInput: invokeHasUnsavedWorkflowInput, confirmWorkflowReplacement: invokeConfirmWorkflowReplacement, beginWorkflowEditorEdit: invokeBeginWorkflowEditorEdit, finishWorkflowEditorEdit: invokeFinishWorkflowEditorEdit, canAdoptReadEditorInput: invokeCanAdoptReadEditorInput, captureWorkflowInputVersion: invokeCaptureWorkflowInputVersion, workflowMutationConfig: invokeWorkflowMutationConfig, workflowFromMutationResponse: invokeWorkflowFromMutationResponse, adoptOwnWorkflowCommandResponse: invokeAdoptOwnWorkflowCommandResponse, createActionBoundary: invokeCreateActionBoundary, executeWorkflowMutation: invokeExecuteWorkflowMutation, retireReplacedWorkflowInput: invokeRetireReplacedWorkflowInput };
}

export function useWorkflowOwnerSource1(runtime: WorkflowRuntime) {
 const { router, orderId, effectiveSelectedDocumentId } = runtime;
 const quadContextRef = useRef({orderId, documentId:effectiveSelectedDocumentId, route:router.asPath});
 return { quadContextRef };
}

export function useWorkflowOwnerSource3(runtime: WorkflowRuntime) {
  const workingInputGenerationRef = useRef(0);
 return { workingInputGenerationRef };
}

export function useWorkflowOwnerSource4(runtime: WorkflowRuntime) {
  const pageOperationGenerationRef = useRef(0);
 return { pageOperationGenerationRef };
}

export function useWorkflowOwnerEffect14(runtime: WorkflowRuntime) {
  const { router, setQuadReview, setQuadReviewLoading, setHeaderAxisReview, setHeaderAxisLoading, setRowAxisReview, setRowAxisLoading, setRecognitionReview, setRecognitionValues, busyGenerationRef, quadContextGenerationRef, quadReadGenerationRef, quadCommandGenerationRef, quadAliveRef, quadBusyOwnerRef, setBusy, quadSourceRef, retireOutput, axisSourceRef } = runtime;
  useEffect(()=>{
    quadAliveRef.current=true;
    const retire = () => {
      retireOutput("download"); retireOutput("preview");
      ++quadContextGenerationRef.current; ++quadReadGenerationRef.current; ++quadCommandGenerationRef.current;
      quadSourceRef.current=null; setQuadReview(null); setQuadReviewLoading(false);
      setHeaderAxisReview(null); setRowAxisReview(null); setRecognitionReview(null); setRecognitionValues({});
      axisSourceRef.current={};
      setHeaderAxisLoading(false); setRowAxisLoading(false);
      if (quadBusyOwnerRef.current===busyGenerationRef.current) setBusy("");
      quadBusyOwnerRef.current=null;
    };
    const unsubscribe=subscribeBrowserSession(retire);
    router.events.on("routeChangeStart",retire);
    return ()=>{quadAliveRef.current=false; retireOutput("download",false); retireOutput("preview",false); ++quadContextGenerationRef.current; ++quadReadGenerationRef.current; ++quadCommandGenerationRef.current; unsubscribe(); router.events.off("routeChangeStart",retire);};
  },[router.events]);
}

export function useWorkflowOwnerSource16(runtime: WorkflowRuntime) {
 const { unsavedSessionRef, quadAuth, hasUnsavedWorkflowInput } = runtime;
 const navigation = useH1LeaveGuard(() => unsavedSessionRef.current === quadAuth() && hasUnsavedWorkflowInput(), []);
 return { navigation };
}

export function useWorkflowOwnerSource2(runtime: WorkflowRuntime) {
 const { quadContextRef } = runtime;
 const quadSourceRef = useRef<{review:QuadReviewPayload; context:typeof quadContextRef.current; generation:number; auth:string} | null>(null);
 return { quadSourceRef };
}

export function useWorkflowOwnerSource12(runtime: WorkflowRuntime) {
  const axisReadGenerationRef = useRef({header:0,row:0});
 return { axisReadGenerationRef };
}

export function useWorkflowOwnerSource13(runtime: WorkflowRuntime) {
 const { captureAxisOwner } = runtime;
 const axisSourceRef = useRef<Partial<Record<"header"|"row",{
    review:HeaderAxisReviewPayload|RowAxisReviewPayload; own:ReturnType<typeof captureAxisOwner>;
  }>>>({});
 return { axisSourceRef };
}

export function useWorkflowOwnerSource10(runtime: WorkflowRuntime) {
 const { capturePageOwner } = runtime;
 const pdfSourceOwnerRef = useRef<ReturnType<typeof capturePageOwner> | null>(null);
 return { pdfSourceOwnerRef };
}

export function useWorkflowOwnerSource11(runtime: WorkflowRuntime) {
 const { capturePageOwner } = runtime;
 const recognitionReviewOwnerRef = useRef<ReturnType<typeof capturePageOwner> | null>(null);
 return { recognitionReviewOwnerRef };
}
