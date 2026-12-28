import { useEffect, useRef } from "react";
import type { WorkflowScreenProps } from "../types";

export function useFaxReview(controller: WorkflowScreenProps["controller"]) {
  const { workflowInputReady, workflow, orderId, sheetDirty, sheetConflict, ocrBindingError,
    effectiveSelectedDocumentId, visibleStep } = controller;
  const attempted = useRef(new Set<string>());
  useEffect(() => {
    const panel = controller.ocrSelectionPanel;
    const sheet = controller.sheetPanel;
    if (!workflowInputReady || !workflow || workflow.order_id !== orderId || sheetDirty || sheetConflict
      || workflow.saved_sheet_id || workflow.ocr_reset || ocrBindingError || panel.busy || panel.displayLoading
      || workflow.ocr_job?.selected_document_id !== effectiveSelectedDocumentId || !effectiveSelectedDocumentId) return;
    const id = workflow.completed_fax_result_id;
    const choose = visibleStep === 2 && panel.displayReadyRef.current === "ocr" && !workflow.selected_ocr_result_id
      && workflow.state === "ocr_completed" && id && panel.ocrResults.some(item => item.ocr_result_id === id);
    const prepare = visibleStep === 3 && panel.displayReadyRef.current === "sheet" && workflow.selected_ocr_result_id
      && workflow.state === "ocr_selected" && !sheet.sheetPayload;
    if (!choose && !prepare) return;
    const key = JSON.stringify([orderId, effectiveSelectedDocumentId, workflow.revision, visibleStep, id || workflow.selected_ocr_result_id]);
    if (attempted.current.has(key)) return;
    attempted.current.add(key);
    if (choose && id) void panel.selectOcr(id);
    else void sheet.generateSheetFromSelectedOcr();
  }, [controller, workflowInputReady, workflow, orderId, sheetDirty, sheetConflict, ocrBindingError, effectiveSelectedDocumentId, visibleStep]);
}
