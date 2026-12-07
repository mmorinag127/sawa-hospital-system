import type { WorkflowV2, OrderVersion, OrderDetail, PreSaveChecks, PreSaveStatus, QuadReviewPayload, HeaderAxisReviewPayload, RecognitionReviewPayload, RowAxisReviewPayload, FacilitySuggestionCandidate, ContextSuggestion, OcrResult, InspectionPayload, SheetPayload, OcrNumericCellItem, SheetAutoEditPatch, SheetAutoEditResult, SheetAnomalyWarning, TargetCellMapItem, OverlayBox, ConfidenceDisplayMode, Step3LayoutMode, OcrPreviewMode, OcrRunMode, OutputPreviewType, OutputPreview, LlmPromptPreset, FacilityOption, FacilityTemplateStatus, ExpandedCellCopyMode, FacilityTemplateColumn, WeekOption, WorkflowRevisionToken } from "../../../features/orders/workflowTypes";
import { editableQuantities, isNumericQuantity, isQuantityField, pendingQuantities, quantityReview } from "../../../features/orders/sheetQuantities";


export const normalizeSheetPayload = (value: unknown): SheetPayload | null => {
  if (!value || typeof value !== "object" || Array.isArray(value)) return null;
  const raw = value as Record<string, unknown>;
  const rows = Array.isArray(raw.rows)
    ? raw.rows
        .filter((row): row is unknown[] => Array.isArray(row))
        .map((row) => row.map((cell) => String(cell ?? "")))
    : [];
  const width = Math.max(
    Array.isArray(raw.fields) ? raw.fields.length : 0,
    Array.isArray(raw.header) ? raw.header.length : 0,
    ...rows.map((row) => row.length),
    1,
  );
  const fields = Array.from({ length: width }, (_, idx) => {
    const valueAtIndex = Array.isArray(raw.fields) ? raw.fields[idx] : undefined;
    return String(valueAtIndex ?? `col${idx + 1}`);
  });
  const header = Array.from({ length: width }, (_, idx) => {
    const valueAtIndex = Array.isArray(raw.header) ? raw.header[idx] : undefined;
    return String(valueAtIndex ?? fields[idx] ?? `col${idx + 1}`);
  });
  return editableQuantities({
    ...raw,
    fields,
    header,
    rows: rows.map((row) => Array.from({ length: width }, (_, idx) => String(row[idx] ?? ""))),
    cell_confidence_rows: Array.isArray(raw.cell_confidence_rows)
      ? raw.cell_confidence_rows
          .filter((row): row is unknown[] => Array.isArray(row))
          .map((row) => Array.from({ length: width }, (_, idx) => String(row[idx] ?? "")))
      : undefined,
    cell_provenance_rows: Array.isArray(raw.cell_provenance_rows)
      ? raw.cell_provenance_rows
          .filter((row): row is unknown[] => Array.isArray(row))
          .map((row) => Array.from({ length: width }, (_, idx) => String(row[idx] ?? "")))
      : undefined,
    ocr_numeric_cell_items: Array.isArray(raw.ocr_numeric_cell_items)
      ? raw.ocr_numeric_cell_items.filter((item): item is OcrNumericCellItem => Boolean(item && typeof item === "object"))
      : undefined,
    ocr_numeric_cell_summary: raw.ocr_numeric_cell_summary && typeof raw.ocr_numeric_cell_summary === "object"
      ? raw.ocr_numeric_cell_summary as Record<string, unknown>
      : undefined,
    target_cell_map: Array.isArray(raw.target_cell_map)
      ? raw.target_cell_map.filter((item): item is TargetCellMapItem => Boolean(item && typeof item === "object"))
      : undefined,
  });
};

export const confidenceTierVisible = (tier: string | null | undefined, mode: ConfidenceDisplayMode) => {
  const normalized = String(tier || "").trim().toLowerCase();
  if (!normalized) return true;
  if (mode === "suggestion") return ["high", "medium", "low"].includes(normalized);
  if (mode === "assisted") return ["high", "medium"].includes(normalized);
  return normalized === "high";
};

export const classificationVisible = (classification: string | null | undefined, mode: ConfidenceDisplayMode) => {
  const normalized = String(classification || "").trim().toLowerCase();
  if (!normalized || normalized === "accepted") return true;
  if (mode === "suggestion") return ["deterministic_candidate", "weak_candidate"].includes(normalized);
  if (mode === "assisted") return normalized === "deterministic_candidate";
  return false;
};

export const isLockedSheetField = (field: string) => ["date_mmdd", "date", "daypart", "menu", "menu_name"].includes(String(field || "").trim());

export const stickyLeftForSheetField = (field: string, colIdx: number) => {
  const normalized = String(field || "").trim();
  if (!isLockedSheetField(normalized)) return undefined;
  if (normalized === "date_mmdd" || normalized === "date" || colIdx === 0) return 34;
  if (normalized === "daypart" || colIdx === 1) return 86;
  return 128;
};

export const sheetWidthClass = (field: string) => {
  const normalized = String(field || "").trim();
  if (normalized === "date_mmdd" || normalized === "date") return "sheet-col-date";
  if (normalized === "daypart") return "sheet-col-daypart";
  if (normalized === "menu" || normalized === "menu_name") return "sheet-col-menu";
  return "sheet-col-quantity";
};

export const sheetFieldIndex = (fields: string[], candidates: string[]) => {
  const normalizedCandidates = new Set(candidates.map((value) => String(value || "").trim()));
  return fields.findIndex((field) => normalizedCandidates.has(String(field || "").trim()));
};

export const effectiveSheetValue = (rows: string[][], rowIndex: number, colIndex: number) => {
  if (colIndex < 0) return "";
  for (let idx = rowIndex; idx >= 0; idx -= 1) {
    const value = String(rows[idx]?.[colIndex] || "").trim();
    if (value) return value;
  }
  return "";
};

export const daypartToneClass = (value: string) => {
  const normalized = String(value || "").trim();
  if (normalized.includes("朝")) return "sheet-row-morning";
  if (normalized.includes("昼")) return "sheet-row-noon";
  if (normalized.includes("夕") || normalized.includes("夜")) return "sheet-row-evening";
  return "";
};

export const sheetRowClassName = (sheet: SheetPayload, rowIndex: number) => {
  const dateIndex = sheetFieldIndex(sheet.fields, ["date_mmdd", "date"]);
  const daypartIndex = sheetFieldIndex(sheet.fields, ["daypart"]);
  const dateValue = effectiveSheetValue(sheet.rows, rowIndex, dateIndex);
  const previousDateValue = rowIndex > 0 ? effectiveSheetValue(sheet.rows, rowIndex - 1, dateIndex) : "";
  const daypartValue = effectiveSheetValue(sheet.rows, rowIndex, daypartIndex);
  const previousDaypartValue = rowIndex > 0 ? effectiveSheetValue(sheet.rows, rowIndex - 1, daypartIndex) : "";
  const dateChanged = rowIndex > 0 && Boolean(dateValue && previousDateValue && dateValue !== previousDateValue);
  const daypartChanged = rowIndex > 0 && !dateChanged && Boolean(daypartValue && previousDaypartValue && daypartValue !== previousDaypartValue);
  return [
    daypartToneClass(daypartValue),
    dateChanged ? "sheet-row-date-boundary" : "",
    daypartChanged ? "sheet-row-daypart-boundary" : "",
  ].filter(Boolean).join(" ");
};
