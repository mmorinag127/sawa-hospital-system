import type { WorkflowV2, OrderVersion, OrderDetail, PreSaveChecks, PreSaveStatus, QuadReviewPayload, HeaderAxisReviewPayload, RecognitionReviewPayload, RowAxisReviewPayload, FacilitySuggestionCandidate, ContextSuggestion, OcrResult, InspectionPayload, SheetPayload, OcrNumericCellItem, SheetAutoEditPatch, SheetAutoEditResult, SheetAnomalyWarning, TargetCellMapItem, OverlayBox, ConfidenceDisplayMode, Step3LayoutMode, OcrPreviewMode, OcrRunMode, OutputPreviewType, OutputPreview, LlmPromptPreset, FacilityOption, FacilityTemplateStatus, ExpandedCellCopyMode, FacilityTemplateColumn, WeekOption, WorkflowRevisionToken } from "../../../features/orders/workflowTypes";
import { dietTypeLabels } from "../constants";

export const normalizeDietTypeToken = (value?: string | null) => {
  const raw = String(value || "").trim();
  if (!raw) return "";
  const compact = raw
    .toLowerCase()
    .replace(/[\s　]+/g, "")
    .replace(/[＿_]/g, "")
    .replace(/[／/・+＋-]/g, "")
    .replace(/[()（）\[\]【】]/g, "");
  if (!compact) return "";
  if ((compact.includes("袋") || compact.includes("bag")) && (compact.includes("regular") || compact.includes("常食") || compact.includes("通常") || compact === "常")) return "regular_bag";
  if (compact.includes("regular") || compact.includes("常食") || compact.includes("通常")) return "regular";
  if (compact.includes("daycare") || compact.includes("通所")) return "daycare";
  if (compact.includes("staff") || compact.includes("職員")) return "staff";
  if (compact.includes("揚げ物禁") || compact.includes("揚物禁") || compact.includes("nofried") || compact.includes("friedfree")) return "no_fried";
  if (compact.includes("tea") || compact.includes("お茶")) return "tea";
  if (compact.includes("business") || compact.includes("事業")) return "business";
  if (compact.includes("diabetes") || compact.includes("糖尿")) return "diabetes";
  if (compact.includes("pregnancy") || compact.includes("妊娠")) return "pregnancy";
  if ((compact.includes("ごま") || compact.includes("sesame")) && (raw.includes("アレル") || compact.includes("allergy"))) return "sesame_allergy";
  if ((compact.includes("肉") || compact.includes("meat")) && (compact.includes("卵") || compact.includes("玉子") || compact.includes("egg")) && (compact.includes("魚") || compact.includes("鯖") || compact.includes("さば") || compact.includes("fish"))) return "forbidden_other";
  if (compact.includes("nomeat") || compact.includes("nobeef") || compact.includes("禁食肉禁") || compact.includes("肉禁")) return "no_meat";
  if (compact.includes("nofish") || compact.includes("禁食魚禁") || compact.includes("魚禁")) return "no_fish";
  if (compact.includes("change1") || compact.includes("変更1")) return "change_1";
  if (compact.includes("change2") || compact.includes("変更2")) return "change_2";
  if (compact === "-" || compact === "placeholder") return "placeholder";
  if (compact === "unknown" || compact === "不明" || compact === "none") return "unknown";
  const hasSoft = compact.includes("soft") || compact.includes("軟");
  const hasMixer = compact.includes("mixer") || compact.includes("mix") || compact.includes("ミキサ");
  if (hasSoft && hasMixer) return "soft_mixer";
  if (hasSoft) return "soft";
  if (hasMixer) return "mixer";
  return compact;
};

export const normalizeFacilityAreaToken = (value?: string | null) => {
  const raw = String(value || "").trim();
  if (!raw) return "X";
  const compact = raw
    .toLowerCase()
    .replace(/[\s　]+/g, "")
    .replace(/[()（）\[\]【】]/g, "");
  if (!compact) return "X";
  if (compact === "花" || compact.includes("hana")) return "2F";
  if (compact === "月" || compact.includes("tsuki")) return "3F";
  if (/^\d+$/.test(compact)) return `${compact}F`;
  const floorMatch = compact.match(/(\d)(?:f|階)/);
  if (floorMatch) return `${floorMatch[1]}F`;
  if (["x", "all", "common", "共通", "none", "null", "na", "n/a", "なし"].includes(compact)) return "X";
  return compact.toUpperCase();
};

export const formatDietType = (value?: string | null) => {
  const token = normalizeDietTypeToken(value || "");
  return dietTypeLabels[token] || value || "不明";
};

export const defaultHeaderForFacilityTemplateColumn = (column: {
  role?: string;
  header?: string;
  name?: string;
  diet_type?: string;
  area_id?: string;
}) => {
  const role = String(column.role || "").trim().toLowerCase();
  const header = String(column.header || "").trim();
  if (header) return header;
  if (role === "date") return "日付";
  if (role === "daypart") return "区分";
  if (role === "menu_name") return "メニュー";
  if (role === "note") return "備考";
  if (role === "quantity") {
    const diet = normalizeDietTypeToken(column.diet_type || column.name || "") || "unknown";
    const area = normalizeFacilityAreaToken(column.area_id || column.name || "");
    const base = formatDietType(diet);
    return area === "X" ? base : `${base}${area}`;
  }
  return "";
};

export const defaultNameForFacilityTemplateColumn = (column: {
  role?: string;
  name?: string;
  diet_type?: string;
  area_id?: string;
}) => {
  const role = String(column.role || "").trim().toLowerCase();
  const explicitName = String(column.name || "").trim();
  if (explicitName) return explicitName;
  if (role === "date") return "date_mmdd";
  if (role === "daypart") return "daypart";
  if (role === "menu_name") return "menu";
  if (role === "note") return "remarks";
  if (role === "quantity") {
    const diet = normalizeDietTypeToken(column.diet_type || "") || "unknown";
    const area = normalizeFacilityAreaToken(column.area_id || "");
    return `qty.${diet}_${area === "X" ? "x" : area.toLowerCase()}`;
  }
  return "";
};

export const isQuantityRole = (role?: string | null) => String(role || "").trim().toLowerCase() === "quantity";

export const createEmptyFacilityTemplateColumn = (index: number): FacilityTemplateColumn => ({
  index,
  role: "quantity",
  header: defaultHeaderForFacilityTemplateColumn({ role: "quantity", diet_type: "unknown", area_id: "X" }),
  header_group: "",
  name: defaultNameForFacilityTemplateColumn({ role: "quantity", diet_type: "unknown", area_id: "X" }),
  diet_type: "unknown",
  area_id: "X",
});

export const normalizeFacilityTemplateColumns = (columns: unknown): FacilityTemplateColumn[] => {
  if (!Array.isArray(columns)) return [];
  return columns
    .filter((item): item is Record<string, unknown> => Boolean(item && typeof item === "object"))
    .map((item, idx) => {
      const role = String(item.role || "").trim().toLowerCase() || "quantity";
      const header = String(item.header || "").trim();
      const headerGroup = String(item.header_group || "").trim();
      const name = String(item.name || "").trim();
      const dietType = role === "quantity"
        ? normalizeDietTypeToken(String(item.diet_type || header || name || "")) || "unknown"
        : String(item.diet_type || "");
      const areaId = role === "quantity"
        ? normalizeFacilityAreaToken(String(item.area_id || header || name || ""))
        : String(item.area_id || "");
      return {
        index: typeof item.index === "number" && Number.isFinite(item.index) ? Number(item.index) : idx,
        source_index: typeof item.source_index === "number" && Number.isFinite(item.source_index) ? Number(item.source_index) : undefined,
        role,
        header: header || defaultHeaderForFacilityTemplateColumn({ role, name, diet_type: dietType, area_id: areaId }),
        header_group: headerGroup,
        name: name || defaultNameForFacilityTemplateColumn({ role, diet_type: dietType, area_id: areaId }),
        diet_type: dietType,
        area_id: areaId,
      };
    })
    .sort((left, right) => left.index - right.index)
    .map((column, idx) => ({ ...column, index: idx }));
};

export const reindexFacilityTemplateColumns = (columns: FacilityTemplateColumn[]) =>
  columns.map((column, idx) => ({ ...column, index: idx }));

export const swapFacilityTemplateColumns = (columns: FacilityTemplateColumn[], leftIndex: number, rightIndex: number) => {
  if (leftIndex === rightIndex || leftIndex < 0 || rightIndex < 0 || leftIndex >= columns.length || rightIndex >= columns.length) {
    return reindexFacilityTemplateColumns(columns);
  }
  const next = columns.map((column) => ({ ...column }));
  const temp = next[leftIndex];
  next[leftIndex] = next[rightIndex];
  next[rightIndex] = temp;
  return reindexFacilityTemplateColumns(next);
};

export const removeFacilityTemplateColumn = (columns: FacilityTemplateColumn[], rowIndex: number) =>
  reindexFacilityTemplateColumns(columns.filter((_, idx) => idx !== rowIndex));

export const buildFacilityTemplateColumnsPayload = (columns: FacilityTemplateColumn[]) =>
  columns.map((column, idx) => {
    const role = String(column.role || "").trim().toLowerCase() || "quantity";
    const header = String(column.header || "").trim();
    const headerGroup = String(column.header_group || "").trim();
    const payload: Record<string, unknown> = { index: idx, role };
    if (typeof column.source_index === "number" && Number.isFinite(column.source_index)) payload.source_index = Number(column.source_index);
    if (header) payload.header = header;
    if (role === "quantity" && headerGroup) payload.header_group = headerGroup;
    return payload;
  });
