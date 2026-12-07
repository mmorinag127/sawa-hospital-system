import type { WorkflowV2, OrderVersion, OrderDetail, PreSaveChecks, PreSaveStatus, QuadReviewPayload, HeaderAxisReviewPayload, RecognitionReviewPayload, RowAxisReviewPayload, FacilitySuggestionCandidate, ContextSuggestion, OcrResult, InspectionPayload, SheetPayload, OcrNumericCellItem, SheetAutoEditPatch, SheetAutoEditResult, SheetAnomalyWarning, TargetCellMapItem, OverlayBox, ConfidenceDisplayMode, Step3LayoutMode, OcrPreviewMode, OcrRunMode, OutputPreviewType, OutputPreview, LlmPromptPreset, FacilityOption, FacilityTemplateStatus, ExpandedCellCopyMode, FacilityTemplateColumn, WeekOption, WorkflowRevisionToken } from "../../../features/orders/workflowTypes";


export const unionOverlayBoxes = (items: Array<{ box: OverlayBox }>): OverlayBox | null => {
  if (!items.length) return null;
  const left = Math.min(...items.map((item) => item.box.left));
  const top = Math.min(...items.map((item) => item.box.top));
  const right = Math.max(...items.map((item) => item.box.left + item.box.width));
  const bottom = Math.max(...items.map((item) => item.box.top + item.box.height));
  const width = Math.max(right - left, 1);
  const height = Math.max(bottom - top, 1);
  return {
    left,
    top,
    width,
    height,
    centerLeft: left + width / 2,
    centerTop: top + height / 2,
  };
};
