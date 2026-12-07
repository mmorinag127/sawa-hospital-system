import type { WorkflowV2, OrderVersion, OrderDetail, PreSaveChecks, PreSaveStatus, QuadReviewPayload, HeaderAxisReviewPayload, RecognitionReviewPayload, RowAxisReviewPayload, FacilitySuggestionCandidate, ContextSuggestion, OcrResult, InspectionPayload, SheetPayload, OcrNumericCellItem, SheetAutoEditPatch, SheetAutoEditResult, SheetAnomalyWarning, TargetCellMapItem, OverlayBox, ConfidenceDisplayMode, Step3LayoutMode, OcrPreviewMode, OcrRunMode, OutputPreviewType, OutputPreview, LlmPromptPreset, FacilityOption, FacilityTemplateStatus, ExpandedCellCopyMode, FacilityTemplateColumn, WeekOption, WorkflowRevisionToken } from "../../features/orders/workflowTypes";


export const recognitionReviewReason = (reason: string): string => ({
  hakodate_blank_input_nonempty_prediction: "認識画像は白紙ですが、文字が読み取られています",
  hakodate_ocr_quantity_non_numeric: "数量として解釈できない文字・記号です",
  hakodate_preprocess_ink_loss: "画像の前処理で筆跡が失われた可能性があります",
  hakodate_ocr_quantity_low_confidence: "認識スコアが確認基準を下回っています",
  hakodate_ocr_quantity_candidate_conflict: "認識候補と読み取り結果が一致していません",
} as Record<string, string>)[reason] ?? `不明な確認理由: ${reason}`;

export const HAKODATE_REVIEW_CANVAS = {
  canvasXPadding: 40,
  pastedImageX: 20,
  pastedImageYGap: 20,
  rectifiedCanvasWidth: 2362,
  rectifiedCanvasHeight: 4273,
};

export const AI_REVIEW_REQUEST_TIMEOUT_MS = 180000;

export const DEFAULT_HEADER_AXIS_REQUEST_TIMEOUT_MS = 300000;

export const MIN_HEADER_AXIS_REQUEST_TIMEOUT_MS = 30000;

export const MAX_HEADER_AXIS_REQUEST_TIMEOUT_MS = 900000;

export const emptyContext = {
  facility_id: "",
  week_start: "",
  week_end: "",
};

export const defaultSheet = {
  rows: [
    {
      date: "",
      daypart: "",
      menu_name: "",
    },
  ],
};

export const CANONICAL_SOURCE_READ_TIMEOUT_MS = 180000;

export const WORKFLOW_READ_PENDING_MESSAGE = "注文情報を取得しています。取得完了後に操作してください。";

export const dietTypeLabels: Record<string, string> = {
  regular: "常食",
  regular_bag: "常食(袋分け)",
  daycare: "通所",
  staff: "職員",
  tea: "お茶",
  business: "事業",
  diabetes: "糖尿",
  pregnancy: "妊娠",
  soft: "軟菜",
  soft_mixer: "軟菜/ミキサー",
  mixer: "ミキサー",
  sesame_allergy: "ゴマアレルギー",
  no_fried: "禁食(揚げ物禁)",
  no_meat: "禁食(肉禁)",
  forbidden_other: "禁食(肉卵魚禁)",
  no_fish: "禁食(魚禁)",
  change_1: "変更1",
  change_2: "変更2",
  placeholder: "-",
  unknown: "不明",
};

export const columnRoleOptions = [
  { value: "date", label: "日付" },
  { value: "daypart", label: "区分" },
  { value: "menu_name", label: "メニュー" },
  { value: "quantity", label: "数量" },
  { value: "note", label: "備考" },
];

export const baseStepLabels = [
  { step: 1, label: "PDF/施設/週次" },
  { step: 2, label: "OCR選択" },
  { step: 3, label: "シート編集" },
  { step: 4, label: "出力確認" },
];

export const llmPromptPresetLabels: Record<LlmPromptPreset, string> = {
  numeric_verification: "数字検証優先",
  column_missing: "列欠損・見切れ補完",
  row_alignment: "行ずれ・区分ずれ補正",
  special_diet_semantics: "特殊食・禁食優先",
  merged_cell_quantity_spans: "結合セルまたがり数量",
  freeform: "自由入力中心",
};
