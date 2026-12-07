import type { WorkflowV2, OrderVersion, OrderDetail, PreSaveChecks, PreSaveStatus, QuadReviewPayload, HeaderAxisReviewPayload, RecognitionReviewPayload, RowAxisReviewPayload, FacilitySuggestionCandidate, ContextSuggestion, OcrResult, InspectionPayload, SheetPayload, OcrNumericCellItem, SheetAutoEditPatch, SheetAutoEditResult, SheetAnomalyWarning, TargetCellMapItem, OverlayBox, ConfidenceDisplayMode, Step3LayoutMode, OcrPreviewMode, OcrRunMode, OutputPreviewType, OutputPreview, LlmPromptPreset, FacilityOption, FacilityTemplateStatus, ExpandedCellCopyMode, FacilityTemplateColumn, WeekOption, WorkflowRevisionToken } from "../../../features/orders/workflowTypes";


export const formatAnomalySeverity = (severity: unknown) => {
  const value = String(severity || "").trim();
  const labels: Record<string, string> = {
    high: "高",
    medium: "中",
    low: "低",
  };
  return labels[value] || value || "-";
};

export const anomalyEvidenceKeys = (warning: SheetAnomalyWarning) => {
  const evidence = warning.evidence;
  const keys = evidence?.keys;
  return keys && typeof keys === "object" && !Array.isArray(keys)
    ? keys as Record<string, unknown>
    : {};
};

export const anomalyContextValue = (warning: SheetAnomalyWarning, key: "date" | "daypart" | "menu") => {
  const direct = String(warning[key] || "").trim();
  if (direct) return direct;
  const evidence = warning.evidence;
  const evidenceValue = evidence && typeof evidence === "object" ? String(evidence[key] || "").trim() : "";
  if (evidenceValue) return evidenceValue;
  return String(anomalyEvidenceKeys(warning)[key] || "").trim();
};

export const formatAnomalyBasis = (warning: SheetAnomalyWarning) => {
  const evidence = warning.evidence || {};
  const baseline = typeof evidence.baseline === "number" || typeof evidence.baseline === "string"
    ? String(evidence.baseline)
    : "";
  const type = String(warning.type || "").trim();
  if (baseline) return `基準 ${baseline}`;
  return type || "-";
};

export const sameSheetPatchTarget = (
  left: { row_index?: number | null; col_index?: number | null; suggested_value?: string | null },
  right: { row_index?: number | null; col_index?: number | null; suggested_value?: string | null },
) => (
  String(left.row_index ?? "").trim() === String(right.row_index ?? "").trim()
  && String(left.col_index ?? "").trim() === String(right.col_index ?? "").trim()
  && String(left.suggested_value || "").trim() === String(right.suggested_value || "").trim()
);

export const removeFirstMatchingItem = <T,>(items: T[], matcher: (item: T) => boolean) => {
  let removed = false;
  return items.filter((item) => {
    if (!removed && matcher(item)) {
      removed = true;
      return false;
    }
    return true;
  });
};

export const removeItemsForSheetCell = <T extends { row_index?: number | null; col_index?: number | null }>(
  items: T[],
  rowIndex: number,
  colIndex: number,
) => items.filter((item) => Number(item.row_index) !== rowIndex || Number(item.col_index) !== colIndex);

export const anomalyReviewWithoutWarning = (
  review: Record<string, unknown> | null | undefined,
  warning: SheetAnomalyWarning,
) => {
  const source = review && typeof review === "object" && !Array.isArray(review) ? review : {};
  const warnings = Array.isArray(source.warnings)
    ? removeFirstMatchingItem(
        source.warnings.filter((item): item is SheetAnomalyWarning => Boolean(item && typeof item === "object")),
        (item) => sameSheetPatchTarget(item, warning),
      )
    : [];
  const summary = source.summary && typeof source.summary === "object" && !Array.isArray(source.summary)
    ? {
        ...source.summary,
        warning_count: warnings.length,
      }
    : { warning_count: warnings.length };
  return { ...source, warnings, summary };
};
