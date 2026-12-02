import type { WorkflowV2, OrderVersion, OrderDetail, PreSaveChecks, PreSaveStatus, QuadReviewPayload, HeaderAxisReviewPayload, RecognitionReviewPayload, RowAxisReviewPayload, FacilitySuggestionCandidate, ContextSuggestion, OcrResult, InspectionPayload, SheetPayload, OcrNumericCellItem, SheetAutoEditPatch, SheetAutoEditResult, SheetAnomalyWarning, TargetCellMapItem, OverlayBox, ConfidenceDisplayMode, Step3LayoutMode, OcrPreviewMode, OcrRunMode, OutputPreviewType, OutputPreview, LlmPromptPreset, FacilityOption, FacilityTemplateStatus, ExpandedCellCopyMode, FacilityTemplateColumn, WeekOption, WorkflowRevisionToken } from "../../../features/orders/workflowTypes";
import { resolveCanonicalFacility, canonicalFacilityResolutionMessage, isPositiveWorkflowRevision, sameRecordedValue, sameQuadOverrideSource, workflowRevisionTokenFromRead } from "../../../features/orders/workflowContracts";
import { normalizeDietLabel, formatWorkflowQuantity, formatWorkflowBagType, extractWorkflowBagRows, buildWorkflowBagSummaryRows, groupWorkflowBagRowsByDate, formatOutputPreviewCell } from "../../../features/orders/workflowBagView";
import { Button, Checkbox, Dialog, DialogActions, DialogContent, DialogTitle, Input, NativeSelect, TextField } from "@mui/material";
import { ThemeProvider } from "@mui/material/styles";
import { JobStatus, sawaTheme } from "@sawa/ui";
import { type KeyboardEvent, type MouseEvent, useEffect, useMemo, useRef, useState } from "react";
import { useRouter } from "next/router";
import Link from "next/link";

import { apiClient, hasActiveSessionAuthHeader } from "../../../services/apiClient";
import { facilityReadSelection, facilityReadConfig } from "../../../services/orderFacilityRead";
import { browserSessionKey, subscribeBrowserSession } from "../../../services/browserSession";
import TopNav from "../../../components/TopNav";
import { useH1LeaveGuard } from "../../../hooks/useH1LeaveGuard";
import OutputHistoryPanel from "../../../components/OutputHistoryPanel";
import { nativeOcrOwner, type NativeOcrOwner } from "../../../features/orders/nativeOcrOwner";
import { editableQuantities, isNumericQuantity, isQuantityField, pendingQuantities, quantityReview } from "../../../features/orders/sheetQuantities";
import {
  deriveWeekValueFromCalendarRange,
  formatWeekLabel,
  isConcreteWeekValue,
  normalizeConcreteWeekValue,
  normalizeWeekValue,
} from "../../../features/orders/orderDetailUtils";


const recognitionReviewReason = (reason: string): string => ({
  hakodate_blank_input_nonempty_prediction: "認識画像は白紙ですが、文字が読み取られています",
  hakodate_ocr_quantity_non_numeric: "数量として解釈できない文字・記号です",
  hakodate_preprocess_ink_loss: "画像の前処理で筆跡が失われた可能性があります",
  hakodate_ocr_quantity_low_confidence: "認識スコアが確認基準を下回っています",
  hakodate_ocr_quantity_candidate_conflict: "認識候補と読み取り結果が一致していません",
} as Record<string, string>)[reason] ?? `不明な確認理由: ${reason}`;


const HAKODATE_REVIEW_CANVAS = {
  canvasXPadding: 40,
  pastedImageX: 20,
  pastedImageYGap: 20,
  rectifiedCanvasWidth: 2362,
  rectifiedCanvasHeight: 4273,
};
const AI_REVIEW_REQUEST_TIMEOUT_MS = 180000;
const DEFAULT_HEADER_AXIS_REQUEST_TIMEOUT_MS = 300000;
const MIN_HEADER_AXIS_REQUEST_TIMEOUT_MS = 30000;
const MAX_HEADER_AXIS_REQUEST_TIMEOUT_MS = 900000;


const emptyContext = {
  facility_id: "",
  week_start: "",
  week_end: "",
};


const defaultSheet = {
  rows: [
    {
      date: "",
      daypart: "",
      menu_name: "",
    },
  ],
};

const formatJson = (value: unknown) => JSON.stringify(value ?? null, null, 2);


const CANONICAL_SOURCE_READ_TIMEOUT_MS = 180000;
const WORKFLOW_READ_PENDING_MESSAGE = "注文情報を取得しています。取得完了後に操作してください。";

const formatApiError = (err: any, fallback: string) => {
  const reviewError = err?.response?.data?.detail;
  if (reviewError?.error === "canonical_lineage_provenance_missing")
    return "保存された施設版を確認できません。Step1で対象週の登録済みテンプレートを確認し、設定を保存してください。";
  if (reviewError === "recognition_review_result_changed") return "確認対象と最新のOCRジョブが一致しません。Step2で最新の読み取り結果を選択してください。原文と保存履歴は変更していません。";
  if (reviewError === "ocr_result_saved_history_conflict") return describeWorkflowBlocker(reviewError);
  if (reviewError === "recognition_acceptance_saved_draft_conflict") return "別のOCR結果に紐づく保存済みシートがあります。編集内容を保持して採用を停止しました。使用するOCRと保存済みシートを確認してください。";
  if (reviewError === "recognition_acceptance_explicit_values_required") return "要確認の全セルについて、空欄または数値を明示指定してください。文字・記号のままでは採用できません。";
  if (err?.response?.status === 428) {
    return "workflow revision を取得できません。再読込してから操作してください。";
  }
  if (err?.response?.status === 409) {
    if (reviewError?.error && reviewError.error !== "workflow_revision_conflict")
      return typeof reviewError.message === "string" ? reviewError.message : describeWorkflowBlocker(reviewError.error);
    return "他の更新と競合しました。編集中の値は保持しています。最新状態を確認してから、もう一度保存してください。";
  }
  const detail = err?.response?.data?.detail;
  if (detail === "facility_template_unresolved") {
    return "施設設定の JSON 正本に帳票テンプレートがありません。施設設定を完了してから、Step1を保存してください。";
  }
  if (detail === "selected_ocr_required" || detail === "selected_ocr_missing") {
    return "正解OCRが未選択です。Step2で使用するOCR結果を一つ選んでから、シートを保存してください。";
  }
  if (detail === "fax_template_id_required") return "帳票レイアウトを選択してください。";
  if (typeof detail === "string") return describeWorkflowBlocker(detail);
  if (detail && typeof detail === "object") {
    const error = (detail as { error?: unknown }).error;
    if (error === "validation_error") {
      const validationErrorLabels: Record<string, string> = {
        template_source_index_missing: "列の物理位置を自動解決できませんでした。ページを再読み込みしてから、列設定をもう一度保存してください。",
        template_source_index_invalid: "列の物理位置が不正です。ページを再読み込みしてから、列設定をもう一度保存してください。",
        template_source_index_duplicate: "同じ物理列に複数の列が割り当てられています。列の追加/削除後に再読み込みしてから保存してください。",
        template_quantity_columns_missing: "数量列がありません。少なくとも1つの数量列を残してください。",
        template_columns_missing: "保存する列がありません。",
      };
      const validation = (detail as { validation?: { errors?: unknown; warnings?: unknown } }).validation;
      const errors = Array.isArray(validation?.errors)
        ? validation.errors
            .map((item) => String(item || "").trim())
            .filter(Boolean)
            .map((item) => validationErrorLabels[item] || item)
        : [];
      const message = (detail as { message?: unknown }).message;
      const prefix = typeof message === "string" && message.trim()
        ? message.trim()
        : "施設テンプレート列の検証に失敗しました。";
      return errors.length ? `${prefix} ${errors.join(" / ")}` : prefix;
    }
    if (error === "menu_entries_missing" || error === "monthly_menu_object_missing" || error === "monthly_menu_lookup_failed") {
      return "対象週の月次メニューが未登録です。メニューを登録してからOCRを実行してください。";
    }
    if (error === "monthly_menu_facility_scope_missing") {
      return "対象施設の月次メニュー差分を解決できません。メニュー設定を確認してください。";
    }
    if (error === "fax_template_not_found") return "存在しない帳票レイアウトが指定されています。";
    const message = (detail as { message?: unknown }).message;
    if (typeof message === "string" && message.trim()) return message;
    return JSON.stringify(detail);
  }
  return String(err?.message || fallback);
};

const normalizeExpandedCellCopyMode = (value?: unknown): ExpandedCellCopyMode => {
  const normalized = String(value || "").trim().toLowerCase();
  if (normalized === "enabled" || normalized === "disabled" || normalized === "auto") return normalized;
  return "auto";
};

const normalizeDietTypeToken = (value?: string | null) => {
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

const normalizeFacilityAreaToken = (value?: string | null) => {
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

const dietTypeLabels: Record<string, string> = {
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

const formatDietType = (value?: string | null) => {
  const token = normalizeDietTypeToken(value || "");
  return dietTypeLabels[token] || value || "不明";
};

const defaultHeaderForFacilityTemplateColumn = (column: {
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

const defaultNameForFacilityTemplateColumn = (column: {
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

const isQuantityRole = (role?: string | null) => String(role || "").trim().toLowerCase() === "quantity";

const createEmptyFacilityTemplateColumn = (index: number): FacilityTemplateColumn => ({
  index,
  role: "quantity",
  header: defaultHeaderForFacilityTemplateColumn({ role: "quantity", diet_type: "unknown", area_id: "X" }),
  header_group: "",
  name: defaultNameForFacilityTemplateColumn({ role: "quantity", diet_type: "unknown", area_id: "X" }),
  diet_type: "unknown",
  area_id: "X",
});

const normalizeFacilityTemplateColumns = (columns: unknown): FacilityTemplateColumn[] => {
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

const reindexFacilityTemplateColumns = (columns: FacilityTemplateColumn[]) =>
  columns.map((column, idx) => ({ ...column, index: idx }));

const swapFacilityTemplateColumns = (columns: FacilityTemplateColumn[], leftIndex: number, rightIndex: number) => {
  if (leftIndex === rightIndex || leftIndex < 0 || rightIndex < 0 || leftIndex >= columns.length || rightIndex >= columns.length) {
    return reindexFacilityTemplateColumns(columns);
  }
  const next = columns.map((column) => ({ ...column }));
  const temp = next[leftIndex];
  next[leftIndex] = next[rightIndex];
  next[rightIndex] = temp;
  return reindexFacilityTemplateColumns(next);
};

const removeFacilityTemplateColumn = (columns: FacilityTemplateColumn[], rowIndex: number) =>
  reindexFacilityTemplateColumns(columns.filter((_, idx) => idx !== rowIndex));

const buildFacilityTemplateColumnsPayload = (columns: FacilityTemplateColumn[]) =>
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

const columnRoleOptions = [
  { value: "date", label: "日付" },
  { value: "daypart", label: "区分" },
  { value: "menu_name", label: "メニュー" },
  { value: "quantity", label: "数量" },
  { value: "note", label: "備考" },
];

const normalizeSheetPayload = (value: unknown): SheetPayload | null => {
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

const stateLabel = (state?: string | null) => {
  const normalized = String(state || "").trim();
  const labels: Record<string, string> = {
    uploaded: "Step1: PDF/施設/週次確認",
    context_confirmed: "Step1完了: OCR実行待ち",
    ocr_blocked: "Step1要対応: OCR実行不可",
    ocr_running: "Step1: OCR実行中",
    ocr_failed: "Step1要対応: OCR失敗",
    ocr_selected: "Step2完了: 正解OCR選択済み",
    sheet_saved: "Step3完了: シート保存済み",
    bagging_ready: "Step4: 出力確認",
    bagging_confirmed: "Step4: 出力確認",
    output_review: "Step4: 出力確認",
    confirmed: "確定済み",
  };
  return labels[normalized] || normalized || "未開始";
};

const describeWorkflowBlocker = (code: string) => {
  const normalized = String(code || "").trim();
  const labels: Record<string, string> = {
    sheet_quantity_review_required: "未確定の数量があります。Step3で原本を確認し、数字を入力するか空欄として確認してください。",
    menu_amount_unresolved: "月次メニューの一人量または単位を確認してください。確定するまで量計算と出力はできません。",
    selected_pdf_document_required: "注文に紐づくFAX PDFを確認してください。",
    ocr_result_saved_history_conflict: "このOCR結果に紐づく保存済みシート・修正候補・出力の履歴があるため、削除できません。現在選択中のOCRと保存内容は保持しています。",
    ocr_reset_execution_active: "実行中または受付済みのOCRがあるため、選択を解除できません。処理完了後に再確認してください。",
    selected_pdf_input_mismatch: "選択したFAX PDFが注文の参照元と一致していません。",
    selected_pdf_digest_required: "FAX PDFの照合情報が不足しているため、処理を停止しています。",
    selected_pdf_generation_required: "FAX PDFの保存版を特定できないため、処理を停止しています。",
    ocr_job_not_recorded: "現在のOCR実行IDが記録されていません。",
    ocr_recorded_job_missing: "記録されたOCRジョブが見つかりません。",
    ocr_recorded_job_order_mismatch: "OCRジョブの注文IDが注文の記録と一致しません。",
    ocr_recorded_job_attempt_mismatch: "OCRジョブの実行回が注文の記録と一致しません。",
    ocr_recorded_job_input_missing: "OCR実行時の原本情報が不足しています。",
    ocr_recorded_job_input_changed: "OCR実行時の入力情報が受付時の記録と一致しません。",
    ocr_recorded_job_document_changed: "OCR実行後に注文のFAX文書が変わっています。",
    ocr_recorded_job_pdf_mismatch: "OCRジョブのFAX文書・保存先・ハッシュが原本と一致しません。",
    ocr_recorded_job_version_changed: "OCRジョブが参照するFAXの版が元の記録と一致しません。",
    sheet_ocr_execution_missing: "保存済みシートの元OCR実行を特定できません。",
    sheet_ocr_review_required: "保存済みシートの数量欄に、数値として扱えない文字・記号が残っています。Step3で該当欄を手動修正して保存してください。OCR原文と保存履歴は保持しています。",
    sheet_identity_review_required: "保存済みシートの日付・食事区分・献立名を特定できない行があります。Step3で該当行を確認してください。数量や対象日を推測して出力は作成しません。",
    recognition_resume_source_required: "手動修正を再開する元の実行情報が不足しています。保存済みの入力内容は保持しています。",
    menu_entries_missing: "対象週の月次メニューが未登録です。メニューを登録してからOCRを実行してください。",
    monthly_menu_object_missing: "対象月の月次メニューが未登録です。メニューを登録してからOCRを実行してください。",
    monthly_menu_lookup_failed: "対象週の月次メニューを解決できません。メニュー登録を確認してください。",
    monthly_menu_facility_scope_missing: "対象施設の月次メニュー差分を解決できません。メニュー設定を確認してください。",
    week_unresolved: "週次が未確定です。Step1で週次を確定してください。",
    facility_template_unresolved: "施設テンプレートが未登録です。",
    quad_estimation_failed: "FAXの表外枠4点を自動推定できませんでした。4点補正を確認してからOCRを再実行してください。",
    template_resolution_failed: "施設テンプレートを解決できませんでした。施設テンプレートと施設区分列を確認してください。",
    hakodate_live_rerun_failed: "箱館方式のOCR処理中に失敗しました。詳細を確認してから再実行してください。",
    bagging_output_enrichment_failed: "出力用の袋分けデータを作成できませんでした。保存済みシートと月次メニューを確認してから、出力確認をやり直してください。",
    bagging_output_empty: "袋分け結果が0件です。保存済みシートの全数量が0であることを確認してから、出力確認を続けてください。",
    bagging_output_invalid: "袋分け結果の形式が不正です。出力確認を停止しました。保存済みシートを確認してからやり直してください。",
    saved_sheet_required: "保存済みシートがありません。Step3でシートを保存してから出力確認を実行してください。",
    saved_sheet_missing: "保存済みシートを取得できません。出力確認を停止しました。Step3でシートを確認して保存し直してください。",
    saved_sheet_template_mismatch: "保存済みシートと施設テンプレートの版が一致しません。出力確認を停止しました。Step3で現在のテンプレートに合わせて保存し直してください。",
    saved_sheet_materialization_failed: "保存済みシートから出力対象を確定できません。出力確認を停止しました。Step3でシート内容を確認してください。",
  };
  return labels[normalized] || normalized;
};

const stepIndexForState = (state?: string | null) => {
  const normalized = String(state || "").trim();
  if (["uploaded", "context_confirmed", "ocr_blocked", "ocr_running", "ocr_failed"].includes(normalized)) return 1;
  if (["ocr_completed"].includes(normalized)) return 2;
  if (["ocr_selected"].includes(normalized)) return 3;
  if (["sheet_saved"].includes(normalized)) return 4;
  if (["bagging_ready"].includes(normalized)) return 4;
  if (["bagging_confirmed"].includes(normalized)) return 4;
  if (["output_review", "confirmed"].includes(normalized)) return 4;
  return 1;
};

const baseStepLabels = [
  { step: 1, label: "PDF/施設/週次" },
  { step: 2, label: "OCR選択" },
  { step: 3, label: "シート編集" },
  { step: 4, label: "出力確認" },
];

const formatFacilityLabel = (facility: FacilityOption) => {
  if (!facility.name) return facility.id;
  return `${facility.name} (${facility.id})`;
};

const weekValueFromRange = (weekStart?: string | null, weekEnd?: string | null) =>
  normalizeConcreteWeekValue(deriveWeekValueFromCalendarRange(weekStart || "", weekEnd || ""));

const weekRangeFromValue = (value?: string | null) => {
  const normalized = normalizeConcreteWeekValue(value);
  const match = normalized.match(/^\d{4}-\d{2}@(\d{4}-\d{2}-\d{2})~(\d{4}-\d{2}-\d{2})$/);
  if (!match) return { week_start: "", week_end: "" };
  return { week_start: match[1], week_end: match[2] };
};

const formatElapsedSeconds = (value?: number | null) => {
  if (typeof value !== "number" || Number.isNaN(value)) return "未計測";
  if (value < 60) return `${value.toFixed(1)}秒`;
  const minutes = Math.floor(value / 60);
  const seconds = Math.round(value - minutes * 60);
  return `${minutes}分${String(seconds).padStart(2, "0")}秒`;
};

const formatOcrProgress = (workflow?: WorkflowV2 | null) => {
  const job = workflow?.ocr_job;
  if (!job) return "-";
  const step = typeof job.progress_step === "number" ? job.progress_step : null;
  const total = typeof job.progress_total === "number" ? job.progress_total : null;
  const label = String(job.progress_label || job.processing_stage || "").trim();
  if (step && total) return `${step}/${total}${label ? ` ${label}` : ""}`;
  return label || String(job.status || "-");
};

const formatDateTime = (value?: string | null) => {
  if (!value) return "-";
  const parsed = new Date(value);
  if (Number.isNaN(parsed.getTime())) return value;
  return parsed.toLocaleString("ja-JP", {
    timeZone: "Asia/Tokyo",
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
  });
};

const contextSuggestionWeekValue = (suggestion?: ContextSuggestion | null) => (
  normalizeConcreteWeekValue(suggestion?.week_code)
  || weekValueFromRange(suggestion?.week_start, suggestion?.week_end)
);

const contextSuggestionWeekLabel = (suggestion?: ContextSuggestion | null) => {
  const value = contextSuggestionWeekValue(suggestion);
  return formatWeekLabel(value) || suggestion?.week_label || value || "未推定";
};

const formatFacilityCandidate = (candidate: FacilitySuggestionCandidate) => {
  const id = String(candidate.facility_id || candidate.id || "").trim();
  const name = String(candidate.facility_name || candidate.name || "").trim();
  const score = candidate.score === undefined || candidate.score === null ? "" : ` / score ${candidate.score}`;
  const reason = candidate.reason ? ` / ${candidate.reason}` : "";
  return `${name || id || "施設候補"}${id && name ? ` (${id})` : ""}${score}${reason}`;
};

const confidenceTierVisible = (tier: string | null | undefined, mode: ConfidenceDisplayMode) => {
  const normalized = String(tier || "").trim().toLowerCase();
  if (!normalized) return true;
  if (mode === "suggestion") return ["high", "medium", "low"].includes(normalized);
  if (mode === "assisted") return ["high", "medium"].includes(normalized);
  return normalized === "high";
};

const classificationVisible = (classification: string | null | undefined, mode: ConfidenceDisplayMode) => {
  const normalized = String(classification || "").trim().toLowerCase();
  if (!normalized || normalized === "accepted") return true;
  if (mode === "suggestion") return ["deterministic_candidate", "weak_candidate"].includes(normalized);
  if (mode === "assisted") return normalized === "deterministic_candidate";
  return false;
};

const isLockedSheetField = (field: string) => ["date_mmdd", "date", "daypart", "menu", "menu_name"].includes(String(field || "").trim());

const stickyLeftForSheetField = (field: string, colIdx: number) => {
  const normalized = String(field || "").trim();
  if (!isLockedSheetField(normalized)) return undefined;
  if (normalized === "date_mmdd" || normalized === "date" || colIdx === 0) return 34;
  if (normalized === "daypart" || colIdx === 1) return 86;
  return 128;
};

const sheetWidthClass = (field: string) => {
  const normalized = String(field || "").trim();
  if (normalized === "date_mmdd" || normalized === "date") return "sheet-col-date";
  if (normalized === "daypart") return "sheet-col-daypart";
  if (normalized === "menu" || normalized === "menu_name") return "sheet-col-menu";
  return "sheet-col-quantity";
};

const sheetFieldIndex = (fields: string[], candidates: string[]) => {
  const normalizedCandidates = new Set(candidates.map((value) => String(value || "").trim()));
  return fields.findIndex((field) => normalizedCandidates.has(String(field || "").trim()));
};

const effectiveSheetValue = (rows: string[][], rowIndex: number, colIndex: number) => {
  if (colIndex < 0) return "";
  for (let idx = rowIndex; idx >= 0; idx -= 1) {
    const value = String(rows[idx]?.[colIndex] || "").trim();
    if (value) return value;
  }
  return "";
};

const daypartToneClass = (value: string) => {
  const normalized = String(value || "").trim();
  if (normalized.includes("朝")) return "sheet-row-morning";
  if (normalized.includes("昼")) return "sheet-row-noon";
  if (normalized.includes("夕") || normalized.includes("夜")) return "sheet-row-evening";
  return "";
};

const sheetRowClassName = (sheet: SheetPayload, rowIndex: number) => {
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


const unionOverlayBoxes = (items: Array<{ box: OverlayBox }>): OverlayBox | null => {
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

const llmPromptPresetLabels: Record<LlmPromptPreset, string> = {
  numeric_verification: "数字検証優先",
  column_missing: "列欠損・見切れ補完",
  row_alignment: "行ずれ・区分ずれ補正",
  special_diet_semantics: "特殊食・禁食優先",
  merged_cell_quantity_spans: "結合セルまたがり数量",
  freeform: "自由入力中心",
};

const formatAiStatus = (status: unknown) => {
  const value = String(status || "").trim();
  if (!value) return "未実行";
  const labels: Record<string, string> = {
    ok: "完了",
    failed: "失敗",
    disabled: "無効",
    skipped_no_api_key: "APIキーなし",
    not_run: "未実行",
  };
  return labels[value] || value;
};

const formatAnomalySeverity = (severity: unknown) => {
  const value = String(severity || "").trim();
  const labels: Record<string, string> = {
    high: "高",
    medium: "中",
    low: "低",
  };
  return labels[value] || value || "-";
};

const anomalyEvidenceKeys = (warning: SheetAnomalyWarning) => {
  const evidence = warning.evidence;
  const keys = evidence?.keys;
  return keys && typeof keys === "object" && !Array.isArray(keys)
    ? keys as Record<string, unknown>
    : {};
};

const anomalyContextValue = (warning: SheetAnomalyWarning, key: "date" | "daypart" | "menu") => {
  const direct = String(warning[key] || "").trim();
  if (direct) return direct;
  const evidence = warning.evidence;
  const evidenceValue = evidence && typeof evidence === "object" ? String(evidence[key] || "").trim() : "";
  if (evidenceValue) return evidenceValue;
  return String(anomalyEvidenceKeys(warning)[key] || "").trim();
};

const formatAnomalyBasis = (warning: SheetAnomalyWarning) => {
  const evidence = warning.evidence || {};
  const baseline = typeof evidence.baseline === "number" || typeof evidence.baseline === "string"
    ? String(evidence.baseline)
    : "";
  const type = String(warning.type || "").trim();
  if (baseline) return `基準 ${baseline}`;
  return type || "-";
};

const sameSheetPatchTarget = (
  left: { row_index?: number | null; col_index?: number | null; suggested_value?: string | null },
  right: { row_index?: number | null; col_index?: number | null; suggested_value?: string | null },
) => (
  String(left.row_index ?? "").trim() === String(right.row_index ?? "").trim()
  && String(left.col_index ?? "").trim() === String(right.col_index ?? "").trim()
  && String(left.suggested_value || "").trim() === String(right.suggested_value || "").trim()
);

const removeFirstMatchingItem = <T,>(items: T[], matcher: (item: T) => boolean) => {
  let removed = false;
  return items.filter((item) => {
    if (!removed && matcher(item)) {
      removed = true;
      return false;
    }
    return true;
  });
};

const removeItemsForSheetCell = <T extends { row_index?: number | null; col_index?: number | null }>(
  items: T[],
  rowIndex: number,
  colIndex: number,
) => items.filter((item) => Number(item.row_index) !== rowIndex || Number(item.col_index) !== colIndex);

const anomalyReviewWithoutWarning = (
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

export default function OrderWorkflowV2Page() {
  const router = useRouter();
  const orderId = router.isReady && typeof router.query.id === "string" && router.query.id !== "[id]"
    ? router.query.id : "";
  const activeOrderIdRef = useRef(orderId);
  activeOrderIdRef.current = orderId;
  const [workflow, setWorkflow] = useState<WorkflowV2 | null>(null);
  const [ocrResetPrompt, setOcrResetPrompt] = useState<{orderId:string;revision:WorkflowRevisionToken;auth:string|null}|null>(null);
  const workflowJobRef = useRef<{orderId:string;workflowOrderId?:string;jobOrderId?:string|null;jobId:string|null;attemptId:string|null;state?:string;native_ingest?:unknown}>({orderId,jobId:null,attemptId:null});
  workflowJobRef.current={orderId,workflowOrderId:workflow?.order_id,jobOrderId:workflow?.ocr_job?.order_id ?? null,
    jobId:workflow?.ocr_job?.ocr_job_id ?? null,attemptId:workflow?.ocr_job?.workflow_attempt_id ?? null,state:workflow?.state,
    ...(workflow?.ocr_job && "native_ingest" in workflow.ocr_job ? {native_ingest:workflow.ocr_job.native_ingest} : {})};
  const [orderDetail, setOrderDetail] = useState<OrderDetail | null>(null);
  const [faxHistoryLoading, setFaxHistoryLoading] = useState(false);
  const faxHistoryRequestRef = useRef(0);
  const faxHistoryAbortRef = useRef<AbortController | null>(null);
  const [ocrResults, setOcrResults] = useState<OcrResult[]>([]);
  const [ocrHistoryBeforeId, setOcrHistoryBeforeId] = useState<string | null>(null);
  const [ocrHistoryLoading, setOcrHistoryLoading] = useState(false);
  const ocrHistoryRequestRef = useRef(0);
  const ocrHistoryAbortRef = useRef<AbortController | null>(null);
  const [inspection, setInspection] = useState<InspectionPayload | null>(null);
  const [rawInspection, setRawInspection] = useState<InspectionPayload | null>(null);
  const ocrCompletionRefreshRef = useRef<string | null>(null);
  const ocrDetailRequestRef = useRef(0);
  const ocrDetailAbortRef = useRef<AbortController | null>(null);
  const rawInspectionRequestRef = useRef(0);
  const rawInspectionAbortRef = useRef<AbortController | null>(null);
  const rawInspectionOpenRef = useRef(false);
  const rawInspectionJson = useMemo(() => rawInspection ? formatJson(rawInspection) : "", [rawInspection]);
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
  const [sheetJson, setSheetJson] = useState(formatJson(defaultSheet));
  const [sheetJsonStale, setSheetJsonStale] = useState(false);
  const [sheetPayload, setSheetPayloadState] = useState<SheetPayload | null>(null);
  const [visibleStep, setVisibleStep] = useState(1);
  const [visibleStepReady, setVisibleStepReady] = useState(false);
  const leavingAfterConfirmRef = useRef(false);
  const [displayEpoch, setDisplayEpoch] = useState(0);
  const [displayLoading, setDisplayLoading] = useState(false);
  const displayRequestRef = useRef(0);
  const displayReadyRef = useRef("");
  const initialDisplayReadRef = useRef<{scope: string; revision: number; order: string; document: string; route: string; auth: string | null; inputGeneration: number} | null>(null);
  const summaryDocumentRef = useRef<{order: string; route: string; document: string} | null>(null);
  const [storedQuadReview, setQuadReview] = useState<QuadReviewPayload | null>(null);
  const [quadReviewLoading, setQuadReviewLoading] = useState(false);
  const [quadReviewMessage, setQuadReviewMessage] = useState("");
  const [manualQuadMode, setManualQuadMode] = useState(false);
  const [manualQuadPoints, setManualQuadPoints] = useState<number[][]>([]);
  const [faxRotation, setFaxRotation] = useState<0 | 180 | null>(null);
  const [storedHeaderAxisReview, setHeaderAxisReview] = useState<HeaderAxisReviewPayload | null>(null);
  const [headerAxisLoading, setHeaderAxisLoading] = useState(false);
  const [headerAxisMessage, setHeaderAxisMessage] = useState("");
  const [headerAxisXs, setHeaderAxisXs] = useState<number[]>([]);
  const [draggingHeaderAxisIndex, setDraggingHeaderAxisIndex] = useState<number | null>(null);
  const [headerAxisTimeoutSeconds, setHeaderAxisTimeoutSeconds] = useState(
    String(DEFAULT_HEADER_AXIS_REQUEST_TIMEOUT_MS / 1000),
  );
  const [selectedHeaderAxisIndex, setSelectedHeaderAxisIndex] = useState<number | null>(null);
  const [headerAxisAddMode, setHeaderAxisAddMode] = useState(false);
  const [storedRowAxisReview, setRowAxisReview] = useState<RowAxisReviewPayload | null>(null);
  const [rowAxisLoading, setRowAxisLoading] = useState(false);
  const [rowAxisMessage, setRowAxisMessage] = useState("");
  const [rowAxisYs, setRowAxisYs] = useState<number[]>([]);
  const [rowDayBoundaries, setRowDayBoundaries] = useState<string[]>([]);
  const [recognitionReview, setRecognitionReview] = useState<RecognitionReviewPayload | null>(null);
  const [recognitionValues, setRecognitionValues] = useState<Record<string, string>>({});
  const [recognitionReviewMode, setRecognitionReviewMode] = useState<"resume" | "adopt">("resume");
  const [draggingRowAxisIndex, setDraggingRowAxisIndex] = useState<number | null>(null);
  const [selectedRowAxisIndex, setSelectedRowAxisIndex] = useState<number | null>(null);
  const [rowAxisAddMode, setRowAxisAddMode] = useState(false);
  const [storedPdfUrl, setPdfUrl] = useState<string>("");
  const [pdfError, setPdfError] = useState<string>("");
  const [selectedDocumentId, setSelectedDocumentIdState] = useState<string>("");
  const [busy, setBusyState] = useState<string>("");
  const busyGenerationRef = useRef(0);
  const quadContextGenerationRef = useRef(0), quadReadGenerationRef = useRef(0), quadCommandGenerationRef = useRef(0);
  const quadAliveRef = useRef(false), quadBusyOwnerRef = useRef<number | null>(null);
  const busyActionRef = useRef("");
  const setBusy = (value:string) => { ++busyGenerationRef.current; busyActionRef.current = value; setBusyState(value); };
  const setSelectedDocumentId = (value:string) => {
    retireOutput("download"); retireOutput("preview");
    ++quadContextGenerationRef.current; ++quadReadGenerationRef.current; ++quadCommandGenerationRef.current;
    setSelectedDocumentIdState(value);
  };
  const [message, setMessage] = useState<string>("");
  const [error, setError] = useState<string>("");
  const [sheetConflict, setSheetConflict] = useState<{ orderId: string; documentId: string; revision: number | null; details: string[] } | null>(null);
  const [quantityOutputBlocked, setQuantityOutputBlocked] = useState(false);
  const quantityJumpRef = useRef<{orderId: string; documentId: string} | null>(null);
  const [step3LayoutMode, setStep3LayoutMode] = useState<Step3LayoutMode>("side-by-side");
  const [ocrPreviewMode, setOcrPreviewMode] = useState<OcrPreviewMode>("overlay");
  const [preSaveChecks, setPreSaveChecks] = useState<PreSaveChecks>({});
  const [preSaveStatus, setPreSaveStatus] = useState<PreSaveStatus>({});
  const [focusedSheetCell, setFocusedSheetCell] = useState<{ rowIndex: number; colIndex: number } | null>(null);
  const sheetPayloadRef = useRef<SheetPayload | null>(null);
  const setSheetPayload = (value: SheetPayload | null | ((current: SheetPayload | null) => SheetPayload | null)) => {
    const rawNext = typeof value === "function" ? value(sheetPayloadRef.current) : value;
    const next = rawNext ? editableQuantities(rawNext) : null;
    sheetPayloadRef.current = next;
    setSheetPayloadState(next);
  };
  const pendingSheetCellEditsRef = useRef<Map<string, { rowIndex: number; colIndex: number; value: string }>>(new Map());
  const sheetDirtyRef = useRef(false);
  const unsavedSessionRef = useRef<string | null>(null);
  const sheetEditGenerationRef = useRef(0);
  const refreshGenerationRef = useRef(0);
  const workflowRevisionRef = useRef<WorkflowRevisionToken | null>(null);
  const selectedOcrResultRef = useRef<WorkflowV2["selected_ocr_result_id"] | undefined>(undefined);
  const workflowEditorVersionsRef = useRef<Record<string, { dirty: boolean; generation: number; baseRevision: number | null; baseIsBootstrap: boolean }>>({});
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
  const [ocrRunMode, setOcrRunMode] = useState<OcrRunMode>("hakodate");
  const [llmProvider, setLlmProvider] = useState<string>("openai");
  const [llmPromptPreset, setLlmPromptPreset] = useState<LlmPromptPreset>("numeric_verification");
  const [llmModelMode, setLlmModelMode] = useState<"flash" | "pro" | "other">("flash");
  const [llmCustomModel, setLlmCustomModel] = useState<string>("");
  const [ocrPrompt, setOcrPrompt] = useState<string>("");
  const [downloadMessage, setDownloadMessage] = useState<string>("");
  const [outputPreview, setOutputPreview] = useState<OutputPreview | null>(null);
  const [outputPreviewMessage, setOutputPreviewMessage] = useState<string>("");
  const [outputPreviewLoading, setOutputPreviewLoading] = useState<boolean>(false);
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
  const quadContextRef = useRef({orderId, documentId:effectiveSelectedDocumentId, route:router.asPath});
  if (quadContextRef.current.orderId!==orderId || quadContextRef.current.documentId!==effectiveSelectedDocumentId || quadContextRef.current.route!==router.asPath) {
    ++quadContextGenerationRef.current;
    quadContextRef.current={orderId,documentId:effectiveSelectedDocumentId,route:router.asPath};
  }
  const quadSourceRef = useRef<{review:QuadReviewPayload; context:typeof quadContextRef.current; generation:number; auth:string} | null>(null);
  const quadAuth = () => hasActiveSessionAuthHeader() ? browserSessionKey() : null;
  const workingInputGenerationRef = useRef(0);
  const pageOperationGenerationRef = useRef(0);
  const facilitySaveGenerationRef = useRef(0), copySaveGenerationRef = useRef(0);
  const facilityReadGenerationRef = useRef(0);
  const capturePageOwner = () => ({
    context:{orderId,documentId:effectiveSelectedDocumentId,route:router.asPath}, generation:quadContextGenerationRef.current,
    auth:quadAuth(), inputGeneration:workingInputGenerationRef.current,
  });
  const ownsPageContext = (own:ReturnType<typeof capturePageOwner>) => quadAliveRef.current
    && Boolean(own.context.orderId)
    && own.auth!==null && own.auth===quadAuth() && own.generation===quadContextGenerationRef.current
    && own.context.orderId===quadContextRef.current.orderId && own.context.documentId===quadContextRef.current.documentId
    && own.context.route===quadContextRef.current.route;
  const ownsPageInput = (own:ReturnType<typeof capturePageOwner>) => ownsPageContext(own)
    && own.inputGeneration===workingInputGenerationRef.current;
  const outputGenerationsRef = useRef({download:0, preview:0});
  const outputEditorSignature = () => Object.fromEntries(
    Object.entries(workflowEditorVersionsRef.current)
      .filter(([,value]) => value.generation!==0)
      .map(([key,value]) => [key,value.generation]),
  );
  const captureActionInput = () => ({
    page: capturePageOwner(),
    sheetGeneration: sheetEditGenerationRef.current,
    selectedOcrResult: selectedOcrResultRef.current,
    revision: workflowRevisionRef.current,
    editors: outputEditorSignature(),
    pendingEdits: Array.from(pendingSheetCellEditsRef.current.values()),
  });
  const ownsActionInput = (input: ReturnType<typeof captureActionInput>) => ownsPageInput(input.page)
    && input.sheetGeneration === sheetEditGenerationRef.current
    && input.selectedOcrResult === selectedOcrResultRef.current
    && sameRecordedValue(input.revision, workflowRevisionRef.current)
    && sameRecordedValue(input.editors, outputEditorSignature())
    && sameRecordedValue(input.pendingEdits, Array.from(pendingSheetCellEditsRef.current.values()));
  const captureOutputInput = () => ({
    page:capturePageOwner(),
    revision:workflowRevisionRef.current ? {...workflowRevisionRef.current} : null,
    sheetGeneration:sheetEditGenerationRef.current,
    editors:outputEditorSignature(),
  });
  const outputOwnersRef = useRef<Partial<Record<"download"|"preview",ReturnType<typeof captureOutputInput>>>>({});
  const ownsOutputInput = (own:ReturnType<typeof captureOutputInput>) => ownsPageInput(own.page)
    && workflow?.order_id===own.page.context.orderId
    && own.revision!==null && sameRecordedValue(own.revision,workflowRevisionRef.current)
    && own.sheetGeneration===sheetEditGenerationRef.current
    && sameRecordedValue(own.editors,outputEditorSignature());
  const retireOutput = (group:"download"|"preview", updateState=true) => {
    ++outputGenerationsRef.current[group]; delete outputOwnersRef.current[group];
    if (!updateState) return;
    if (group==="download") setDownloadMessage("");
    else { setOutputPreviewLoading(false); setOutputPreviewMessage(""); setOutputPreview(null); }
  };
  const beginOutput = (group:"download"|"preview") => {
    retireOutput(group);
    const own=captureOutputInput(), operation=outputGenerationsRef.current[group];
    if (!ownsOutputInput(own)) return null;
    outputOwnersRef.current[group]=own;
    return () => operation===outputGenerationsRef.current[group] && ownsOutputInput(own);
  };
  const ownsOutputPopup = (popup:Window|null, original:Document|null) => {
    try { return !!popup && !popup.closed && original!==null && popup.document===original && popup.location.href==="about:blank"; }
    catch { return false; }
  };
  const captureOutputPopup = (popup:Window|null) => {
    const original=popup ? popup.document : null;
    let retired=false;
    const retire=() => { retired=true; };
    const events=["beforeunload","pagehide","hashchange","popstate"] as const;
    events.forEach(event => popup?.addEventListener(event,retire));
    return {
      current:() => !retired && ownsOutputPopup(popup,original),
      release:() => {
        try { events.forEach(event => popup?.removeEventListener(event,retire)); }
        catch { /* A navigated popup is no longer ours. */ }
      },
    };
  };
  useEffect(() => {
    for (const group of ["download","preview"] as const) {
      const own=outputOwnersRef.current[group];
      if (own && !ownsOutputInput(own)) retireOutput(group);
    }
  });
  const pdfSourceOwnerRef = useRef<ReturnType<typeof capturePageOwner> | null>(null);
  const recognitionReviewOwnerRef = useRef<ReturnType<typeof capturePageOwner> | null>(null);
  const pdfUrl = pdfSourceOwnerRef.current && ownsPageContext(pdfSourceOwnerRef.current) ? storedPdfUrl : "";
  const renderedInputGeneration=workingInputGenerationRef.current;
  const axisReadGenerationRef = useRef({header:0,row:0});
  const captureAxisOwner = (axis:"header"|"row") => ({...capturePageOwner(),editorGeneration:editorVersion(axis).generation,sheetGeneration:sheetEditGenerationRef.current});
  const ownsAxisInput = (axis:"header"|"row",own:ReturnType<typeof captureAxisOwner>) => ownsPageInput(own)
    && own.editorGeneration===editorVersion(axis).generation && own.sheetGeneration===sheetEditGenerationRef.current;
  const axisSourceRef = useRef<Partial<Record<"header"|"row",{
    review:HeaderAxisReviewPayload|RowAxisReviewPayload; own:ReturnType<typeof captureAxisOwner>;
  }>>>({});
  const captureQuadOwner = () => ({
    context:{orderId,documentId:effectiveSelectedDocumentId,route:router.asPath}, generation:quadContextGenerationRef.current,
    auth:quadAuth(), editorGeneration:editorVersion("quad").generation,
    sheetGeneration:sheetEditGenerationRef.current,
    inputGeneration:workingInputGenerationRef.current,
  });
  const ownsQuadContext = (own:ReturnType<typeof captureQuadOwner>) => quadAliveRef.current
    && own.auth!==null && own.auth===quadAuth() && own.generation===quadContextGenerationRef.current
    && own.context.orderId===quadContextRef.current.orderId && own.context.documentId===quadContextRef.current.documentId
    && own.context.route===quadContextRef.current.route;
  const ownsQuadInput = (own:ReturnType<typeof captureQuadOwner>) => ownsQuadContext(own)
    && own.editorGeneration===editorVersion("quad").generation && own.sheetGeneration===sheetEditGenerationRef.current
    && own.inputGeneration===workingInputGenerationRef.current;
  const quadSource=quadSourceRef.current;
  const quadReview=quadSource && quadAliveRef.current && quadSource.auth===quadAuth()
    && quadSource.generation===quadContextGenerationRef.current
    && sameRecordedValue(quadSource.context,quadContextRef.current) ? storedQuadReview : null;
  const headerAxisReview=axisSourceRef.current.header && ownsPageContext(axisSourceRef.current.header.own) ? storedHeaderAxisReview : null;
  const rowAxisReview=axisSourceRef.current.row && ownsPageContext(axisSourceRef.current.row.own) ? storedRowAxisReview : null;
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
  useEffect(()=>{
    quadSourceRef.current=null; setQuadReview(null); setQuadReviewMessage(""); setQuadReviewLoading(false);
    setHeaderAxisReview(null); setRowAxisReview(null); setRecognitionReview(null); setRecognitionValues({});
    axisSourceRef.current={};
    if (renderedInputGeneration===workingInputGenerationRef.current) {
      setManualQuadPoints([]); setManualQuadMode(false); setFaxRotation(null); finishWorkflowEditorEdit("quad");
    }
    if (quadBusyOwnerRef.current===busyGenerationRef.current) setBusy("");
    quadBusyOwnerRef.current=null;
  },[orderId,effectiveSelectedDocumentId,router.asPath]);
  const selectedDocumentVersion = documentVersionOptions.find(
    (version) => String(version.document_id || "").trim() === effectiveSelectedDocumentId,
  ) || null;
  const invalidateSheetPreSaveChecks = () => {
    setPreSaveChecks({});
    setPreSaveStatus({});
  };
  const markSheetDirty = () => {
    sheetEditGenerationRef.current += 1;
    beginWorkflowEditorEdit("sheet");
    sheetDirtyRef.current = true;
    setSheetDirty(true);
  };
  const markSheetJsonStale = () => {
    markSheetDirty();
    setSheetJsonStale(true);
  };
  const markSheetClean = () => {
    finishWorkflowEditorEdit("sheet");
    sheetDirtyRef.current = false;
    setSheetDirty(false);
  };
  const editorVersion = (editor: string) => {
    if (!workflowEditorVersionsRef.current[editor]) {
      workflowEditorVersionsRef.current[editor] = { dirty: false, generation: 0, baseRevision: null, baseIsBootstrap: false };
    }
    return workflowEditorVersionsRef.current[editor];
  };
  const hasDirtyWorkflowEditor = () => Object.values(workflowEditorVersionsRef.current).some((entry) => entry.dirty);
  const hasUnsavedWorkflowInput = (preservedEditor?: string) => (
    preservedEditor !== "sheet" && (sheetDirtyRef.current || pendingSheetCellEditsRef.current.size > 0)
  ) || Object.entries(workflowEditorVersionsRef.current).some(([editor, entry]) => editor !== preservedEditor && entry.dirty);
  const navigation = useH1LeaveGuard(() => unsavedSessionRef.current === quadAuth() && hasUnsavedWorkflowInput(), []);
  const confirmWorkflowReplacement = (preservedEditor?: string) => !hasUnsavedWorkflowInput(preservedEditor)
    || window.confirm("未保存の変更を破棄して処理を続けますか？");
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
  const finishWorkflowEditorEdit = (editor: string) => {
    const current = editorVersion(editor);
    current.dirty = false;
    current.baseRevision = null;
    current.baseIsBootstrap = false;
  };
  const adoptReadWorkflow = (next: WorkflowV2 | null | undefined) => {
    if (!next) return;
    selectedOcrResultRef.current = next.selected_ocr_result_id;
    workflowJobRef.current={orderId:next.order_id,workflowOrderId:next.order_id,jobOrderId:next.ocr_job?.order_id ?? null,
      jobId:next.ocr_job?.ocr_job_id ?? null,attemptId:next.ocr_job?.workflow_attempt_id ?? null,state:next.state,
      ...(next.ocr_job && "native_ingest" in next.ocr_job ? {native_ingest:next.ocr_job.native_ingest} : {})};
    setWorkflow(next);
    const token = workflowRevisionTokenFromRead(next);
    if (!sameRecordedValue(token,workflowRevisionRef.current)) {
      retireOutput("download"); retireOutput("preview");
    }
    if (token) {
      workflowRevisionRef.current = token;
      return;
    }
    workflowRevisionRef.current = null;
    setError("workflow revision が不正です。再読込してから操作してください。");
  };
  const canAdoptReadEditorInput = (editor: string) => !editorVersion(editor).dirty;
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
  const workflowFromMutationResponse = (data: unknown): WorkflowV2 | null => {
    if (!data || typeof data !== "object") return null;
    const candidate = Object.prototype.hasOwnProperty.call(data,"workflow") ? (data as { workflow?: unknown }).workflow : data;
    return candidate && typeof candidate === "object" ? candidate as WorkflowV2 : null;
  };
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
  type ActionAdoption = <T>(publish: () => T) => T;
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
  const discardSheetDraft = () => {
    sheetEditGenerationRef.current += 1;
    pendingSheetCellEditsRef.current.clear();
    markSheetClean();
    setSheetPayload(null);
    setSheetJson(formatJson(defaultSheet));
    setSheetJsonStale(false);
  };
  // Call only inside an owned successful source-command adoption, never at consent time.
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
  const applyPreSaveState = (
    checks: PreSaveChecks | null | undefined,
    status?: PreSaveStatus | null,
  ) => {
    const normalized = checks || {};
    setPreSaveChecks(normalized);
    setPreSaveStatus(status || {});
  };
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
  const getHeaderAxisTimeoutMs = () => {
    const seconds = Number(headerAxisTimeoutSeconds);
    const normalizedSeconds = Number.isFinite(seconds) && seconds > 0
      ? seconds
      : DEFAULT_HEADER_AXIS_REQUEST_TIMEOUT_MS / 1000;
    return Math.min(
      MAX_HEADER_AXIS_REQUEST_TIMEOUT_MS,
      Math.max(MIN_HEADER_AXIS_REQUEST_TIMEOUT_MS, Math.round(normalizedSeconds * 1000)),
    );
  };
  const getHeaderAxisExpectedCount = () => {
    const evidence = headerAxisReview?.axis_evidence;
    if (!evidence || typeof evidence !== "object") return 0;
    const direct = Number((evidence as Record<string, unknown>).template_x_count);
    if (Number.isFinite(direct) && direct > 0) return Math.round(direct);
    const templateXs = (evidence as Record<string, unknown>).template_xs;
    if (Array.isArray(templateXs) && templateXs.length > 0) return templateXs.length;
    return 0;
  };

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
  const facilityConfigReadKeyRef = useRef(facilityConfigReadKey);
  facilityConfigReadKeyRef.current = facilityConfigReadKey;
  const facilitySaveReadOwnerRef = useRef<(() => boolean) | null>(null);
  const [facilityConfigLoadedKey, setFacilityConfigLoadedKey] = useState("");
  const workflowBlockers = Array.isArray(workflow?.blockers)
    ? workflow.blockers.map((item) => String(item || "").trim()).filter(Boolean)
    : [];
  const menuAmountResolution = workflow?.saved_sheet_id
    ? workflow.menu_amount_resolution
    : orderDetail?.menu_amount_resolution;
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
  useEffect(() => {
    const target = quantityJumpRef.current;
    if (!target || visibleStep !== 3 || displayLoading || displayReadyRef.current !== "sheet") return;
    quantityJumpRef.current = null;
    if (target.orderId !== orderId || target.documentId !== effectiveSelectedDocumentId) return;
    const first = pendingQuantities(sheetPayload)[0];
    if (!first) return;
    document.querySelector<HTMLInputElement>(
      `[data-sheet-row="${first.row_index}"][data-sheet-col="${first.col_index}"]`,
    )?.focus();
  }, [visibleStep, displayLoading, sheetPayload, orderId, effectiveSelectedDocumentId]);
  const jumpToQuantityReview = () => {
    quantityJumpRef.current = {orderId, documentId: effectiveSelectedDocumentId};
    setVisibleStep(3);
  };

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

  const resolveTargetOverlayBox = (item: TargetCellMapItem | null | undefined): OverlayBox | null => {
    const bbox = item?.bbox;
    if (!bbox || bbox.length !== 4 || !overlayImageSize.width || !overlayImageSize.height) return null;
    const center = Array.isArray(item?.center) && item.center.length >= 2 ? item.center : null;
    const values = [...bbox, ...(center || [])];
    const normalized = values.every((value) => value >= -0.02 && value <= 1.2);
    if (!normalized && overlayCoordinateTransform) {
      const mapX = (value: number) => (
        (overlayCoordinateTransform.offsetX + value * overlayCoordinateTransform.rawToReviewScale)
        * overlayCoordinateTransform.renderScaleX
      );
      const mapY = (value: number) => (
        (overlayCoordinateTransform.offsetY + value * overlayCoordinateTransform.rawToReviewScale)
        * overlayCoordinateTransform.renderScaleY
      );
      const left = mapX(bbox[0]);
      const top = mapY(bbox[1]);
      const right = mapX(bbox[2]);
      const bottom = mapY(bbox[3]);
      const width = Math.max(right - left, 1);
      const height = Math.max(bottom - top, 1);
      if (!Number.isFinite(left) || !Number.isFinite(top) || !Number.isFinite(width) || !Number.isFinite(height)) {
        return null;
      }
      return {
        left,
        top,
        width,
        height,
        centerLeft: center ? mapX(center[0]) : left + width / 2,
        centerTop: center ? mapY(center[1]) : top + height / 2,
      };
    }
    const coordinateWidth = overlayCoordinateMax.x || overlayImageSize.naturalWidth || 1;
    const coordinateHeight = overlayCoordinateMax.y || overlayImageSize.naturalHeight || 1;
    const scaleX = normalized ? overlayImageSize.width : overlayImageSize.width / coordinateWidth;
    const scaleY = normalized ? overlayImageSize.height : overlayImageSize.height / coordinateHeight;
    const left = bbox[0] * scaleX;
    const top = bbox[1] * scaleY;
    const right = bbox[2] * scaleX;
    const bottom = bbox[3] * scaleY;
    const width = Math.max(right - left, 1);
    const height = Math.max(bottom - top, 1);
    if (!Number.isFinite(left) || !Number.isFinite(top) || !Number.isFinite(width) || !Number.isFinite(height)) {
      return null;
    }
    return {
      left,
      top,
      width,
      height,
      centerLeft: center ? center[0] * scaleX : left + width / 2,
      centerTop: center ? center[1] * scaleY : top + height / 2,
    };
  };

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

  const refreshAll = async (
    callerCurrent: () => boolean = () => true,
    expectedJob: {jobId:string;attemptId:string} | NativeOcrOwner | null = null,
    adopt: ActionAdoption = (publish) => publish(),
    displayScope: "initial" | "summary" | "ocr" | "sheet" | "output" = "summary",
    signal?: AbortSignal,
  ) => {
    if (!orderId) return;
    const own=capturePageOwner();
    if (!ownsPageInput(own) || !callerCurrent()) return;
    const requestedOrderId = orderId;
    if (displayScope === "initial") initialDisplayReadRef.current = null;
    const refreshGeneration = refreshGenerationRef.current + 1;
    refreshGenerationRef.current = refreshGeneration;
    faxHistoryRequestRef.current += 1;
    faxHistoryAbortRef.current?.abort();
    setFaxHistoryLoading(false);
    ocrHistoryRequestRef.current += 1;
    ocrHistoryAbortRef.current?.abort();
    setOcrHistoryLoading(false);
    ocrDetailRequestRef.current += 1;
    ocrDetailAbortRef.current?.abort();
    rawInspectionRequestRef.current += 1;
    rawInspectionAbortRef.current?.abort();
    const requestedRevision = workflowRevisionRef.current?.revision;
    const displayParams = new URLSearchParams({scope: displayScope});
    if (selectedDocumentId && orderDetail?.id === orderId) displayParams.set("selected_document_id", selectedDocumentId);
    const inspectionRes = await apiClient.get<InspectionPayload>(`/orders/${orderId}/workflow-v2/display?${displayParams}`, {signal, timeout: CANONICAL_SOURCE_READ_TIMEOUT_MS}).catch(err=>{
      if (signal?.aborted) return null;
      if (refreshGeneration===refreshGenerationRef.current && requestedOrderId===activeOrderIdRef.current
        && ownsPageInput(own) && callerCurrent()) throw err;
      return null;
    });
    if (!inspectionRes) return;
    const workflowRes = {data: inspectionRes.data.workflow};
    const staleRead = refreshGeneration !== refreshGenerationRef.current
      || requestedOrderId !== activeOrderIdRef.current
      || !ownsPageInput(own) || !callerCurrent();
    if (staleRead) return;
    if (!workflowRes.data) throw new Error("workflow 読取応答が不正です。");
    const initial = displayScope === "initial";
    const initialStep = stepIndexForState(workflowRes.data.state);
    const expectedScope = initial ? (initialStep === 2 ? "ocr" : initialStep === 3 ? "sheet" : initialStep === 4 ? "output" : "summary") : displayScope;
    if (inspectionRes.data.display_scope !== expectedScope) throw new Error("表示範囲の読取応答が不正です。");
    if (initial && expectedScope !== "summary" && !inspectionRes.data.loaded_sections?.includes(expectedScope)) {
      throw new Error("表示範囲の読取応答が不完全です。");
    }
    if (!initial && displayScope !== "summary" && requestedRevision !== workflowRes.data.revision) {
      throw new Error("状態更新のため再読込が必要です。");
    }
    if (workflowRes.data.order_id !== requestedOrderId) {
      throw new Error("workflow 読取応答の注文が一致しません。");
    }
    const orderHeader = inspectionRes.data.order_header;
    if (!orderHeader || orderHeader.id !== requestedOrderId) {
      throw new Error("注文ヘッダーの読取応答が不正です。");
    }
    if (expectedJob!==null) {
      if ("executionKind" in expectedJob) {
        const actual = nativeOcrOwner(workflowRes.data.ocr_job, requestedOrderId);
        if (expectedJob.executionKind !== "native" || workflowRes.data.order_id !== requestedOrderId
            || !actual || actual.jobId !== expectedJob.jobId || actual.executionId !== expectedJob.executionId) return false;
      } else if (workflowRes.data.ocr_job && "native_ingest" in workflowRes.data.ocr_job
          || workflowRes.data.ocr_job?.ocr_job_id!==expectedJob.jobId
          || workflowRes.data.ocr_job?.workflow_attempt_id!==expectedJob.attemptId) return false;
    }
    const {ocr_candidates: candidates, ...inspectionData} = inspectionRes.data;
    if (expectedScope !== "summary" && expectedScope !== "output" && (!candidates || candidates.order_id !== requestedOrderId
      || !Array.isArray(candidates.results)
      || candidates.results.some(item => !item || typeof item.ocr_result_id !== "string")
      || typeof candidates.workflow_state !== "string"
      || !Array.isArray(candidates.blockers) || candidates.blockers.some(item => typeof item !== "string")
      || !(candidates.selected_ocr_result_id === null || typeof candidates.selected_ocr_result_id === "string")
      || !(candidates.candidate_template_version_id === null || typeof candidates.candidate_template_version_id === "string")
      || !Number.isInteger(candidates.hidden_template_mismatch_result_count)
      || candidates.hidden_template_mismatch_result_count < 0)) {
      throw new Error("OCR候補の読取応答が不正です。");
    }
    const adopted = adopt(() => {
      adoptReadWorkflow(workflowRes.data);
      setOrderDetail(orderHeader);
      if (inspectionRes.data.loaded_sections?.includes("sheet")) applyPreSaveState(
        inspectionRes.data.pre_save_checks || workflowRes.data.pre_save_checks || {},
        inspectionRes.data.pre_save_status || null,
      );
      if (canAdoptReadEditorInput("expandedCellCopy")) {
        setExpandedCellCopyMode(normalizeExpandedCellCopyMode(workflowRes.data.expanded_cell_copy_mode));
      }
      if (candidates) {
        setOcrResults(candidates.results);
        setOcrHistoryBeforeId(candidates.next_before_id || null);
      }
      setInspection((previous) => initial || displayScope === "summary" ? inspectionData : {...previous, ...inspectionData});
      if (initial || displayScope === "summary") {
        displayReadyRef.current = "";
        initialDisplayReadRef.current = initial ? {scope: expectedScope, revision: workflowRes.data.revision,
          order: own.context.orderId, document: own.context.documentId || String(orderHeader.current_version?.document_id
            || orderHeader.versions?.find((version) => version.is_current)?.document_id || "").trim(),
          route: own.context.route, auth: own.auth, inputGeneration: own.inputGeneration} : null;
        if (!candidates) {
          setOcrResults([]);
          setOcrHistoryBeforeId(null);
        }
        setDisplayEpoch((epoch) => epoch + 1);
      }
      rawInspectionRequestRef.current += 1;
      setRawInspection(null);
      const savedSheet = inspectionRes.data.saved_sheet?.sheet;
      const canReplaceSheet = !sheetDirtyRef.current && pendingSheetCellEditsRef.current.size === 0 && canAdoptReadEditorInput("sheet");
      if (inspectionRes.data.loaded_sections?.includes("sheet") && savedSheet && canReplaceSheet) {
        const normalizedSavedSheet = normalizeSheetPayload(savedSheet);
        if (!sameRecordedValue(sheetPayloadRef.current, normalizedSavedSheet)) {
          ++sheetEditGenerationRef.current;
        }
        setSheetPayload(normalizedSavedSheet);
        setSheetJsonStale(true);
      } else if (inspectionRes.data.loaded_sections?.includes("sheet") && !savedSheet && canReplaceSheet) {
        discardSheetDraft();
      }
      const confirmedContext = {
        facility_id: workflowRes.data.facility_id || "",
        week_start: workflowRes.data.week_start || "",
        week_end: workflowRes.data.week_end || "",
      };
      if (canAdoptReadEditorInput("context")) {
        setContextForm((current) => {
          if (confirmedContext.facility_id || confirmedContext.week_start || confirmedContext.week_end) {
            return confirmedContext;
          }
          if (current.facility_id || current.week_start || current.week_end) {
            return current;
          }
          return emptyContext;
        });
        const workflowWeekValue = weekValueFromRange(workflowRes.data.week_start, workflowRes.data.week_end);
        setWeekDraft((current) => workflowWeekValue || current || "");
      }
      return true;
    });
    if (adopted && rawInspectionOpenRef.current) void loadRawInspection(true);
    return adopted;
  };

  const loadFaxHistoryPage = async () => {
    const cursor = orderDetail?.versions_next_before_id;
    if (!cursor || faxHistoryLoading) return;
    const own = capturePageOwner();
    const generation = refreshGenerationRef.current;
    const revision = workflowRevisionRef.current?.revision ?? 0;
    const currentDocument = currentDocumentId;
    const request = ++faxHistoryRequestRef.current;
    faxHistoryAbortRef.current?.abort();
    const controller = new AbortController();
    faxHistoryAbortRef.current = controller;
    const isCurrent = () => !controller.signal.aborted && request === faxHistoryRequestRef.current
      && ownsPageInput(own) && generation === refreshGenerationRef.current
      && revision === (workflowRevisionRef.current?.revision ?? 0);
    if (!isCurrent()) return;
    setFaxHistoryLoading(true);
    try {
      const response = await apiClient.get<{order_id: string; workflow_revision: number;
        items: OrderVersion[]; total: number; next_before_id: string | null; current_version: OrderVersion | null}>(
        `/orders/${orderId}/versions?before_id=${encodeURIComponent(cursor)}&expected_workflow_revision=${revision}`,
        {signal: controller.signal, timeout: CANONICAL_SOURCE_READ_TIMEOUT_MS});
      if (!isCurrent()) return;
      const page = response.data;
      if (page.order_id !== own.context.orderId || page.workflow_revision !== revision
        || !Array.isArray(page.items) || page.items.some(item => typeof item?.id !== "string"
          || typeof item.document_id !== "string") || page.next_before_id === cursor
        || String(page.current_version?.document_id || "") !== currentDocument) {
        throw new Error("FAX履歴が更新されました。再読込してください。");
      }
      setOrderDetail(current => {
        if (!current || !isCurrent()) return current;
        const existing = new Set((current.versions || []).map(item => item.id));
        return {...current, versions: [...(current.versions || []), ...page.items.filter(item => !existing.has(item.id))],
          version_count: page.total, versions_next_before_id: page.next_before_id};
      });
    } catch (error) {
      if (isCurrent()) setError(formatApiError(error, "FAX履歴の取得に失敗しました"));
    } finally {
      if (request === faxHistoryRequestRef.current) setFaxHistoryLoading(false);
    }
  };

  const loadOcrHistoryPage = async () => {
    if (!ocrHistoryBeforeId || ocrHistoryLoading) return;
    const own = capturePageOwner();
    const generation = refreshGenerationRef.current;
    const revision = workflowRevisionRef.current?.revision;
    const cursor = ocrHistoryBeforeId;
    const request = ++ocrHistoryRequestRef.current;
    ocrHistoryAbortRef.current?.abort();
    const controller = new AbortController();
    ocrHistoryAbortRef.current = controller;
    const isCurrent = () => !controller.signal.aborted && request === ocrHistoryRequestRef.current
      && ownsPageInput(own) && generation === refreshGenerationRef.current
      && revision === workflowRevisionRef.current?.revision;
    if (!isCurrent()) return;
    setOcrHistoryLoading(true);
    try {
      const response = await apiClient.get<InspectionPayload>(
        `/orders/${orderId}/workflow-v2/display?scope=ocr&history_before_id=${encodeURIComponent(cursor)}`,
        {signal: controller.signal, timeout: CANONICAL_SOURCE_READ_TIMEOUT_MS},
      );
      if (!isCurrent()) return;
      const candidates = response.data.ocr_candidates;
      if (response.data.workflow?.revision !== revision || response.data.workflow?.order_id !== own.context.orderId
          || candidates?.order_id !== own.context.orderId || !Array.isArray(candidates.results)
          || candidates.results.some(item => typeof item?.ocr_result_id !== "string")
          || candidates.next_before_id === cursor) throw new Error("OCR履歴が更新されました。再読込してください。");
      setOcrResults(current => {
        const existing = new Set(current.map(item => item.ocr_result_id));
        return [...current, ...candidates.results.filter(item => !existing.has(item.ocr_result_id))];
      });
      setOcrHistoryBeforeId(candidates.next_before_id || null);
    } catch (error) {
      if (isCurrent()) setError(formatApiError(error, "OCR履歴の取得に失敗しました"));
    } finally {
      if (request === ocrHistoryRequestRef.current) setOcrHistoryLoading(false);
    }
  };

  const loadOcrResultDetail = async (ocrResultId: string, callerCurrent: () => boolean = () => true) => {
    if (!orderId) return null;
    const own = capturePageOwner();
    if (!ownsPageInput(own) || !callerCurrent()) return null;
    const revision = workflowRevisionRef.current?.revision;
    const refreshGeneration = refreshGenerationRef.current;
    ocrDetailAbortRef.current?.abort();
    const controller = new AbortController();
    const request = ++ocrDetailRequestRef.current;
    ocrDetailAbortRef.current = controller;
    let response: {data: OcrResult & {workflow_revision?: number}};
    try {
      response = await apiClient.get<OcrResult & {workflow_revision?: number}>(
        `/orders/${orderId}/workflow-v2/inspection-detail/${ocrResultId}`, {signal: controller.signal},
      );
    } catch (err) {
      if (controller.signal.aborted || request !== ocrDetailRequestRef.current
        || !ownsPageInput(own) || !callerCurrent()) return null;
      throw err;
    }
    if (!ownsPageInput(own) || !callerCurrent() || request !== ocrDetailRequestRef.current) return null;
    if (refreshGeneration !== refreshGenerationRef.current || response.data.ocr_result_id !== ocrResultId
      || response.data.workflow_revision !== revision || workflowRevisionRef.current?.revision !== revision) {
      throw new Error("状態更新のため再読込が必要です。");
    }
    setOcrResults((current) => current.map((item) => item.ocr_result_id === ocrResultId ? {...response.data, detail_state: undefined} : item));
    return response.data;
  };

  const loadRawInspection = async (open: boolean) => {
    rawInspectionOpenRef.current = open;
    if (!open) {
      rawInspectionRequestRef.current += 1;
      rawInspectionAbortRef.current?.abort();
      rawInspectionAbortRef.current = null;
      setRawInspection(null);
      return;
    }
    if (!orderId) return;
    const own = capturePageOwner();
    const request = ++rawInspectionRequestRef.current;
    const refreshGeneration = refreshGenerationRef.current;
    const revision = workflowRevisionRef.current?.revision;
    rawInspectionAbortRef.current?.abort();
    const controller = new AbortController();
    rawInspectionAbortRef.current = controller;
    try {
      const response = await apiClient.get<InspectionPayload>(`/orders/${orderId}/workflow-v2/inspection?history_details=true`, {signal: controller.signal, timeout: CANONICAL_SOURCE_READ_TIMEOUT_MS});
      if (!ownsPageInput(own) || request !== rawInspectionRequestRef.current
        || !rawInspectionOpenRef.current) return;
      if (refreshGeneration !== refreshGenerationRef.current || response.data.order_id !== orderId
        || response.data.workflow?.revision !== revision || workflowRevisionRef.current?.revision !== revision) {
        setError("状態更新のため再読込が必要です。");
        return;
      }
      setRawInspection(response.data);
    } catch (err) {
      if (ownsPageInput(own) && request === rawInspectionRequestRef.current && rawInspectionOpenRef.current
        && !controller.signal.aborted) setError(formatApiError(err, "raw JSON の取得に失敗しました"));
    }
  };

  useEffect(() => {
    refreshGenerationRef.current += 1;
    setVisibleStepReady(false);
    displayReadyRef.current = "";
    initialDisplayReadRef.current = null;
    displayRequestRef.current += 1;
    setOcrResults([]);
    faxHistoryRequestRef.current += 1;
    faxHistoryAbortRef.current?.abort();
    setFaxHistoryLoading(false);
    setOcrHistoryBeforeId(null);
    setOcrHistoryLoading(false);
    ocrHistoryRequestRef.current += 1;
    ocrHistoryAbortRef.current?.abort();
    sheetEditGenerationRef.current += 1;
    sheetDirtyRef.current = false;
    workflowEditorVersionsRef.current = {};
    sheetAutoEditJobInputRef.current = null;
    quantityJumpRef.current = null;
    setQuantityOutputBlocked(false);
    setSheetConflict(null);
    pendingSheetCellEditsRef.current.clear();
    ocrCompletionRefreshRef.current = null;
    ocrDetailRequestRef.current += 1;
    ocrDetailAbortRef.current?.abort();
    rawInspectionRequestRef.current += 1;
    rawInspectionAbortRef.current?.abort();
    rawInspectionOpenRef.current = false;
    setRawInspection(null);
    setSheetDirty(false);
    setSheetPayload(null);
    setSheetJson(formatJson(defaultSheet));
    setSheetJsonStale(false);
    setLocalAnomalyReview(null);
    setSheetAutoEditResult(null);
    setSelectedAnomalyIndex(null);
    setSelectedAutoEditIndex(null);
  }, [orderId]);

  useEffect(() => () => {
    faxHistoryRequestRef.current += 1;
    faxHistoryAbortRef.current?.abort();
    ocrHistoryRequestRef.current += 1;
    ocrHistoryAbortRef.current?.abort();
    ocrDetailRequestRef.current += 1;
    ocrDetailAbortRef.current?.abort();
    rawInspectionRequestRef.current += 1;
    rawInspectionAbortRef.current?.abort();
  }, []);

  useEffect(() => {
    if (!orderId) return;
    const previous = summaryDocumentRef.current;
    summaryDocumentRef.current = {order: orderId, route: router.asPath, document: effectiveSelectedDocumentId};
    // Resolving the current document from this response is not a new selection.
    if (previous?.order === orderId && previous.route === router.asPath && !previous.document
        && effectiveSelectedDocumentId === currentDocumentId && workflow?.order_id === orderId
        && Number.isInteger(workflow.revision)) return;
    const own=capturePageOwner();
    let active=true;
    const controller = new AbortController();
    const current=()=>active && ownsPageInput(own);
    void refreshAll(current, null, (publish) => publish(), "initial", controller.signal).catch((err) => {
      if (current()) setError(formatApiError(err, "workflow-v2 の取得に失敗しました"));
    });
    return ()=>{active=false;controller.abort();};
  }, [orderId,effectiveSelectedDocumentId,router.asPath]);

  useEffect(() => {
    if (leavingAfterConfirmRef.current || !workflowRevisionRef.current || !visibleStepReady || !orderId || workflow?.order_id !== orderId || !Number.isInteger(workflow?.revision)) return;
    const scope = visibleStep === 2 ? "ocr" : visibleStep === 3 ? "sheet" : visibleStep === 4 ? "output" : null;
    if (!scope) { setDisplayLoading(false); displayReadyRef.current = "summary"; return; }
    const own = capturePageOwner();
    const request = ++displayRequestRef.current;
    const controller = new AbortController();
    let active = true;
    const current = () => active && request === displayRequestRef.current && ownsPageInput(own);
    setDisplayLoading(true);
    displayReadyRef.current = "";
    void (async () => {
      const initialRead = initialDisplayReadRef.current;
      const adopted = initialRead?.scope === scope && initialRead.revision === workflow.revision
        && initialRead.order === own.context.orderId && initialRead.document === own.context.documentId
        && initialRead.route === own.context.route && initialRead.auth === own.auth
        && initialRead.inputGeneration === own.inputGeneration
        ? true : await refreshAll(current, null, (publish) => publish(), scope, controller.signal);
      if (!adopted || !current()) return;
      if (initialDisplayReadRef.current === initialRead) initialDisplayReadRef.current = null;
      displayReadyRef.current = scope;
    })().catch((err) => {
      if (current() && !controller.signal.aborted) setError(formatApiError(err, "表示データの取得に失敗しました"));
    }).finally(() => {
      if (active && request === displayRequestRef.current) setDisplayLoading(false);
    });
    return () => { active = false; controller.abort(); };
  }, [orderId, workflow?.order_id, workflow?.revision, visibleStep, visibleStepReady, displayEpoch]);

  useEffect(() => {
    if (!orderDetail || !currentDocumentId) return;
    if (!selectedDocumentId) {
      setQuadReview(null);
      setManualQuadPoints([]);
      setSelectedDocumentId(currentDocumentId);
      return;
    }
    if (
      documentVersionOptions.length
      && !documentVersionOptions.some((version) => String(version.document_id || "").trim() === selectedDocumentId)
    ) {
      setQuadReview(null);
      setManualQuadPoints([]);
      setSelectedDocumentId(currentDocumentId);
    }
  }, [currentDocumentId, documentVersionOptions, orderDetail, selectedDocumentId]);

  useEffect(() => () => {
    if (sheetAutoEditPollRef.current !== null) {
      window.clearTimeout(sheetAutoEditPollRef.current);
      sheetAutoEditPollRef.current = null;
    }
  }, []);

  useEffect(() => {
    if (!orderId || workflow?.state !== "ocr_running") return undefined;
    const own=capturePageOwner();
    const jobId=workflow.ocr_job?.ocr_job_id;
    const attemptId=workflow.ocr_job?.workflow_attempt_id;
    const native = Boolean(workflow.ocr_job && "native_ingest" in workflow.ocr_job);
    const nativeOwner = native ? nativeOcrOwner(workflow.ocr_job, orderId) : null;
    if (typeof jobId!=="string" || !jobId || (native ? !nativeOwner || workflow.order_id!==orderId : typeof attemptId!=="string" || !attemptId)) {
      if (ownsPageContext(own)) setError("OCR進捗の実job IDまたはattempt IDが未記録です。進捗読取を停止しています。");
      return undefined;
    }
    let active=true;
    let polling=false;
    const progressController = new AbortController();
    const current=()=> {
      const recorded = workflowJobRef.current;
      if (!active || !ownsPageContext(own) || recorded.orderId!==own.context.orderId
          || recorded.jobId!==jobId || recorded.state!=="ocr_running") return false;
      if (!native) return !("native_ingest" in recorded) && recorded.attemptId===attemptId;
      if (recorded.workflowOrderId!==orderId) return false;
      const actual = nativeOcrOwner({ocr_job_id:recorded.jobId,order_id:recorded.jobOrderId,
        workflow_attempt_id:recorded.attemptId,native_ingest:recorded.native_ingest},orderId);
      return actual !== null && actual.executionId===nativeOwner?.executionId;
    };
    const timer = window.setInterval(() => {
      if (!current() || polling) return;
      polling=true;
      const readOwn=capturePageOwner();
      const readGeneration=refreshGenerationRef.current;
      const readRevision=workflowRevisionRef.current?.revision;
      const readCurrent=()=>current() && ownsPageInput(readOwn);
      const refreshProgress = async () => {
        const pendingRefresh=refreshAll(readCurrent, native ? nativeOwner! : {jobId,attemptId:attemptId as string});
        const refreshGeneration=refreshGenerationRef.current;
        try {
          return await pendingRefresh;
        } catch (err) {
          if (readCurrent() && refreshGeneration===refreshGenerationRef.current
              && workflowRevisionRef.current?.revision===readRevision) {
            setError(formatApiError(err, "OCR完了結果の取得に失敗しました"));
          }
          return false;
        }
      };
      void apiClient.get<Pick<WorkflowV2, "order_id" | "state" | "ocr_job" | "common_job_status"> & {workflow_revision?: number}>(
        `/orders/${orderId}/workflow-v2/ocr-progress`,
        {signal: progressController.signal},
      ).then(async (response) => {
        if (!readCurrent() || readGeneration !== refreshGenerationRef.current) return;
        const progress = response.data;
        const actual = native ? nativeOcrOwner(progress.ocr_job, orderId) : null;
        const owned = progress.order_id === orderId
          && progress.ocr_job?.ocr_job_id === jobId
          && (native ? actual?.executionId === nativeOwner?.executionId : progress.ocr_job?.workflow_attempt_id === attemptId);
        if (!owned && readCurrent()) {
          setError("OCR進捗のjobが変更、またはattemptが変更されました。元のjobの進捗読取を停止しています。");
          active=false; window.clearInterval(timer);
          return;
        }
        if (!owned) return;
        if (progress.workflow_revision !== workflowRevisionRef.current?.revision) {
          await refreshProgress();
          return;
        }
        if (progress.state === "ocr_running") {
          setWorkflow((currentWorkflow) => currentWorkflow?.order_id === orderId
            && currentWorkflow.revision === progress.workflow_revision
            ? {...currentWorkflow, ocr_job: progress.ocr_job, common_job_status: progress.common_job_status}
            : currentWorkflow);
          return;
        }
        const completionKey = `${jobId}:${native ? nativeOwner?.executionId : attemptId}`;
        if (ocrCompletionRefreshRef.current === completionKey) return;
        const accepted = await refreshProgress();
        if (accepted === true && readCurrent()) {
          ocrCompletionRefreshRef.current = completionKey;
          active=false;
          window.clearInterval(timer);
        }
      }).catch((err) => {
        if (!readCurrent() || readGeneration !== refreshGenerationRef.current) return;
        if (workflowRevisionRef.current?.revision !== readRevision) return;
        setError(formatApiError(err, "OCR進捗の取得に失敗しました"));
        const detail = err?.response?.data?.detail;
        if (typeof detail === "string" && (detail.startsWith("ocr_recorded_job_") || detail === "ocr_job_not_recorded")) {
          active=false; window.clearInterval(timer);
          setWorkflow(currentWorkflow => ownsPageInput(readOwn)
            && readGeneration === refreshGenerationRef.current
            && currentWorkflow?.order_id === orderId && currentWorkflow.revision === readRevision
            && currentWorkflow.ocr_job?.ocr_job_id === jobId
            && (native ? nativeOcrOwner(currentWorkflow.ocr_job, orderId)?.executionId === nativeOwner?.executionId
              : currentWorkflow.ocr_job?.workflow_attempt_id === attemptId)
            ? {...currentWorkflow, ocr_job: null, common_job_status: null, ocr_job_binding_error: detail}
            : currentWorkflow);
        }
      }).finally(() => {
        polling=false;
      });
    }, 3000);
    return () => {active=false;progressController.abort();window.clearInterval(timer);};
  }, [orderId,workflow?.order_id,workflow?.state,workflow?.ocr_job?.order_id,workflow?.ocr_job?.ocr_job_id,workflow?.ocr_job?.workflow_attempt_id,
    workflow?.ocr_job?.native_ingest?.mode,workflow?.ocr_job?.native_ingest?.intake_protocol,workflow?.ocr_job?.native_ingest?.execution_id,
    Boolean(workflow?.ocr_job && "native_ingest" in workflow.ocr_job),effectiveSelectedDocumentId,router.asPath]);

  useEffect(() => {
    if (!router.isReady || !orderId || visibleStep !== 1.5) return;
    void loadQuadReview();
  }, [router.isReady, orderId, visibleStep,effectiveSelectedDocumentId]);

  useEffect(() => {
    if (!router.isReady || !orderId || visibleStep !== 1.6) return;
    void loadHeaderAxisReview();
  }, [router.isReady, orderId, visibleStep,effectiveSelectedDocumentId]);

  useEffect(() => {
    if (!router.isReady || !orderId || visibleStep !== 1.7) return;
    void loadRowAxisReview();
  }, [router.isReady, orderId, visibleStep,effectiveSelectedDocumentId]);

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

  useEffect(() => {
    let active = true;
    const loadFacilities = async () => {
      setFacilityOptionsLoading(true);
      setFacilityOptionsError("");
      try {
        const res = await apiClient.get("/facilities");
        if (!active) return;
        const raw = Array.isArray(res.data?.facilities) ? res.data.facilities : [];
        const normalized = raw
          .map((item: any) => ({
            id: String(item?.id || ""),
            name: String(item?.name || ""),
          }))
          .filter((item: FacilityOption) => item.id);
        normalized.sort((a: FacilityOption, b: FacilityOption) => (
          a.name.localeCompare(b.name, "ja") || a.id.localeCompare(b.id, "ja")
        ));
        setFacilityOptions(normalized);
      } catch {
        if (!active) return;
        setFacilityOptions([]);
        setFacilityOptionsError("施設一覧の取得に失敗しました。");
      } finally {
        if (active) setFacilityOptionsLoading(false);
      }
    };
    loadFacilities();
    return () => {
      active = false;
    };
  }, []);

  useEffect(() => {
    if (facilitySaveReadOwnerRef.current?.()) return;
    if (!visibleStepReady || (visibleStep !== 3 && (visibleStep < 1 || visibleStep >= 2))) return;
    void loadFacilityTemplateStatus(contextForm.facility_id);
  }, [facilityConfigReadKey, visibleStep, visibleStepReady]);

  useEffect(() => {
    const indices = new Set(facilityTemplateColumnDraft.map((column, idx) => String(column.index ?? idx)));
    if (facilityTemplateSwapLeft && !indices.has(facilityTemplateSwapLeft)) {
      setFacilityTemplateSwapLeft("");
    }
    if (facilityTemplateSwapRight && !indices.has(facilityTemplateSwapRight)) {
      setFacilityTemplateSwapRight("");
    }
  }, [facilityTemplateColumnDraft, facilityTemplateSwapLeft, facilityTemplateSwapRight]);

  useEffect(() => {
    if (!router.isReady || !orderId) return;
    let active = true;
    const loadWeekOptions = async () => {
      setWeekOptionsLoading(true);
      setWeekOptionsError("");
      try {
        const res = await apiClient.get(`/orders/${orderId}/week-options`);
        if (!active) return;
        const options = Array.isArray(res.data?.options)
          ? res.data.options
              .map((item: any) => ({
                week_id: normalizeWeekValue(item?.week_id),
                label: String(item?.label || item?.week_id || ""),
                date_from: typeof item?.date_from === "string" ? item.date_from : null,
                date_to: typeof item?.date_to === "string" ? item.date_to : null,
                selected: Boolean(item?.selected),
              }))
              .filter((item: WeekOption) => item.week_id)
          : [];
        setWeekOptions(options);
        if (!canAdoptReadEditorInput("context")) return;
        setWeekDraft((current) => {
          const currentNormalized = normalizeWeekValue(current);
          if (currentNormalized) return currentNormalized;
          const workflowWeekValue = weekValueFromRange(workflow?.week_start, workflow?.week_end);
          if (workflowWeekValue) return workflowWeekValue;
          const selectedOptionWeek = options.find((item: WeekOption) => item.selected)?.week_id || "";
          if (selectedOptionWeek) {
            const selectedRange = weekRangeFromValue(selectedOptionWeek);
            setContextForm((form) => (
              form.week_start || form.week_end
                ? form
                : { ...form, week_start: selectedRange.week_start, week_end: selectedRange.week_end }
            ));
          }
          return selectedOptionWeek;
        });
      } catch (err: any) {
        if (!active) return;
        if (err?.response?.status !== 404) {
          setWeekOptionsError("週候補の取得に失敗しました。必要なら例外範囲を設定してください。");
        }
        setWeekOptions([]);
      } finally {
        if (active) setWeekOptionsLoading(false);
      }
    };
    if (!visibleStepReady || visibleStep !== 1) return;
    loadWeekOptions();
    return () => {
      active = false;
    };
  }, [router.isReady, orderId, workflow?.week_end, workflow?.week_start, visibleStep, visibleStepReady]);

  useEffect(() => {
    if (workflow?.state) {
      setVisibleStep(geometryReviewPending ? geometryReviewStep : stepIndexForState(workflow.state));
      setVisibleStepReady(true);
    }
  }, [workflow?.state, geometryReviewPending, geometryReviewStep]);

  useEffect(() => {
    const syncOverlayImageSize = () => {
      const image = overlayImageRef.current;
      if (!image) return;
      setOverlayImageSize({
        naturalWidth: image.naturalWidth,
        naturalHeight: image.naturalHeight,
        width: image.clientWidth,
        height: image.clientHeight,
      });
    };
    syncOverlayImageSize();
    window.addEventListener("resize", syncOverlayImageSize);
    return () => window.removeEventListener("resize", syncOverlayImageSize);
  }, [selectedOcrOverlayUrl, selectedOcrSheetReviewBaseUrl, step3LayoutMode, visibleStep]);

  useEffect(() => {
    if (!router.isReady || !orderId || !visibleStepReady) return;
    const own=capturePageOwner();
    let active = true;
    let objectUrl = "";
    const current=()=>active && ownsPageContext(own);
    const retire=()=>{
      active=false;
      if (objectUrl) { URL.revokeObjectURL(objectUrl); objectUrl=""; }
      pdfSourceOwnerRef.current=null;
      setPdfUrl(""); setPdfError("");
    };
    const unsubscribe=subscribeBrowserSession(retire);
    router.events.on("routeChangeStart",retire);
    setPdfUrl("");
    setPdfError("");
    const needsOriginalPdf = visibleStep === 1 || visibleStep === 1.5
      || ((visibleStep === 2 || visibleStep === 3) && ocrPreviewMode === "original");
    if (!needsOriginalPdf) {
      return () => { active = false; unsubscribe(); router.events.off("routeChangeStart", retire); };
    }
    const controller = new AbortController();
    if (!current() || !own.context.documentId) {
      setPdfError("選択PDF・注文・認証を確認してから再取得してください。");
      return ()=>{active=false;unsubscribe();router.events.off("routeChangeStart",retire);};
    }
    apiClient
      .get<Blob>(`/orders/${own.context.orderId}/document`, {
        params: { document_id: own.context.documentId },
        responseType: "blob",
        signal: controller.signal,
      })
      .then((res) => {
        if (!current()) return;
        objectUrl = URL.createObjectURL(res.data);
        pdfSourceOwnerRef.current=own;
        setPdfUrl(objectUrl);
      })
      .catch((err) => {
        if (!current() || controller.signal.aborted) return;
        const status = err?.response?.status;
        setPdfError(status === 404 ? "原本FAX PDFを現在取得できません。" : "PDFの取得に失敗しました。");
      });
    return () => {
      active = false;
      controller.abort();
      if (objectUrl) URL.revokeObjectURL(objectUrl);
      unsubscribe(); router.events.off("routeChangeStart",retire);
    };
  }, [router.isReady, orderId, effectiveSelectedDocumentId,router.asPath,router.events,visibleStep,visibleStepReady,ocrPreviewMode]);

  const runAction = async (
    label: string,
    action: (boundary: {
      current: () => boolean;
      assertCurrent: () => void;
      adopt: ActionAdoption;
      captureContinuation: () => () => boolean;
    }) => Promise<void>,
    options: { successMessage?: string; nextStep?: number; refreshAfter?: boolean; replacesInput?: boolean; preservedEditor?: string } = {},
  ) => {
    if (workflowRevisionRef.current === null) {
      setError(WORKFLOW_READ_PENDING_MESSAGE);
      return;
    }
    const neededScope = visibleStep === 2 ? "ocr" : visibleStep === 3 ? "sheet" : visibleStep === 4 ? "output" : "summary";
    if (displayLoading || displayReadyRef.current !== neededScope) {
      setError("表示データの取得完了後に操作してください。");
      return;
    }
    if (options.replacesInput && !confirmWorkflowReplacement(options.preservedEditor)) return;
    const own=capturePageOwner(), operation=++pageOperationGenerationRef.current;
    if (!ownsPageInput(own)) { setError("注文・PDF・認証を確認してから操作してください。"); return; }
    setBusy(label);
    const busyOwner=busyGenerationRef.current;
    const { current, assertCurrent, adopt, captureContinuation } = createActionBoundary(
      () => operation === pageOperationGenerationRef.current && busyOwner === busyGenerationRef.current,
      () => operation === pageOperationGenerationRef.current,
    );
    rawInspectionRequestRef.current += 1;
    setRawInspection(null);
    setError("");
    setMessage("");
    setSheetConflict(null);
    setQuantityOutputBlocked(false);
    const sheetAction = label.startsWith("Step3 ") || label.startsWith("Step4 ");
    try {
      if (!current()) return;
      if (sheetAction && sheetAutoEditJobInputRef.current?.ownsContext()) {
        await settleOwnedSheetJob(adopt, current);
      }
      await action({ current, assertCurrent, adopt, captureContinuation });
      if (!current()) return;
      if (options.refreshAfter !== false) {
        await refreshAll(current, null, adopt);
      }
      if (!current()) return;
      if (options.nextStep) {
        setVisibleStep(options.nextStep);
      }
      setMessage(options.successMessage || `${label} が完了しました`);
    } catch (err: any) {
      if (!current()) return;
      const detail = err?.response?.data?.detail;
      if (sheetAction && (detail === "sheet_quantity_review_required" || detail?.error === "sheet_quantity_review_required")) {
        setQuantityOutputBlocked(true);
        setError(describeWorkflowBlocker("sheet_quantity_review_required"));
        return;
      }
      if (sheetAction && err?.response?.status === 409
        && detail?.error === "workflow_revision_conflict") {
        await readSheetConflict(current);
        if (current()) setError("注文の状態が変わりました。入力は保持しています。下の差分を確認してください。");
        return;
      }
      if (err?.response?.data?.detail === "facility_template_unresolved") {
        setVisibleStep(1);
        await refreshAll(current, null, adopt).catch(() => undefined);
        if (!current()) return;
        await loadFacilityTemplateStatus(contextForm.facility_id,current).catch(() => undefined);
      }
      if (!current()) return;
      setError(formatApiError(err, `${label} に失敗しました`));
    } finally {
      if (operation===pageOperationGenerationRef.current && busyOwner===busyGenerationRef.current && quadAliveRef.current) setBusy("");
    }
  };

  const loadRecognitionReview = (mode: RecognitionReviewPayload["mode"], ocrResultId?: string) => runAction("セル画像取得", async ({assertCurrent, adopt}) => {
    const response = await apiClient.get<RecognitionReviewPayload>(`/orders/${orderId}/workflow-v2/recognition-review`,
      {params: {document_id: effectiveSelectedDocumentId, ocr_result_id: ocrResultId, mode}});
    assertCurrent();
    const review = response.data;
    if (review.order_id !== orderId || review.source_receipt?.selected_pdf_receipt?.document_id !== effectiveSelectedDocumentId
        || (ocrResultId !== undefined && review.source_receipt.recognition_evidence_run_id !== ocrResultId)
        || review.source_receipt.workflow_revision !== workflowRevisionRef.current?.revision || !Array.isArray(review.cells)
        || review.mode !== mode
        || review.mode !== review.source_receipt.recognition_mode
        || !Number.isInteger(review.retained_cell_count) || review.retained_cell_count < 0
        || new Set(review.cells.map(cell => cell.cell)).size !== review.cells.length) {
      throw new Error("注文・PDF・入力版が変わりました。再取得してください。");
    }
    adopt(() => {setRecognitionReview(review); setRecognitionValues({});});
  }, {refreshAfter: false, successMessage: "確認対象のセル画像を取得しました", replacesInput: editorVersion("recognition").dirty});

  const saveRecognitionReview = () => runAction("セル訂正保存", async ({assertCurrent, adopt}) => {
    if (!recognitionReview || recognitionReview.order_id !== orderId
        || recognitionReview.source_receipt.workflow_revision !== workflowRevisionRef.current?.revision) {
      throw new Error("入力版が変わりました。セル画像を再取得してください。");
    }
    const captured = adopt(() => {beginWorkflowEditorEdit("recognition", true); return captureWorkflowInputVersion("recognition");});
    const response = await apiClient.put(`/orders/${orderId}/workflow-v2/recognition-review`,
      {source_receipt: recognitionReview.source_receipt, values: recognitionValues}, workflowMutationConfig(captured));
    assertCurrent();
    adopt(() => {
      if (!adoptOwnWorkflowCommandResponse(response.data, captured)) throw new Error("セル訂正中に入力が変更されました。");
      finishWorkflowEditorEdit("recognition"); setRecognitionReview(null); setRecognitionValues({});
    });
  }, {successMessage: "手入力を保存しました。OCR再実行から保存したセル対応で処理を再開できます"});

  const openRecognitionResume = (ocrResultId?: string, mode: RecognitionReviewPayload["mode"] = "diagnostic_subset/v1") => {
    setRecognitionReviewMode("resume");
    recognitionReviewOwnerRef.current = capturePageOwner();
    return loadRecognitionReview(mode, ocrResultId);
  };

  const loadRecognitionAcceptance = (ocrResultId: string) => runAction("セル画像取得", async ({assertCurrent, adopt}) => {
    if (editorVersion("sheet").dirty) throw new Error("未保存のシート編集があります。保存してから読み取り結果を確認してください。");
    const response = await apiClient.get<RecognitionReviewPayload>(`/orders/${orderId}/workflow-v2/recognition-review`,
      {params: {document_id: effectiveSelectedDocumentId, ocr_result_id: ocrResultId}});
    assertCurrent();
    const review = response.data;
    if (review.order_id !== orderId || review.source_receipt?.selected_pdf_receipt?.document_id !== effectiveSelectedDocumentId
        || (ocrResultId !== undefined && review.source_receipt.recognition_evidence_run_id !== ocrResultId)
        || review.source_receipt.workflow_revision !== workflowRevisionRef.current?.revision || !Array.isArray(review.cells)) {
      throw new Error("注文・PDF・入力版が変わりました。再取得してください。");
    }
    const reviewCells = review.review_cells;
    if (!reviewCells?.length
        || reviewCells.some(cell => !review.cells.some(image => image.cell === cell.sheet_cell))) {
      throw new Error("確認対象とセル画像が一致しません。再取得してください。");
    }
    adopt(() => {
      setRecognitionReviewMode("adopt");
      recognitionReviewOwnerRef.current = capturePageOwner();
      setRecognitionReview(review);
      setRecognitionValues(Object.fromEntries(reviewCells
        .filter(cell => /^[0-9]+$/.test(cell.raw_text)).map(cell => [cell.sheet_cell, cell.raw_text])));
    });
  }, {refreshAfter: false, successMessage: "確認対象のセル画像を取得しました"});

  const acceptRecognitionReview = () => runAction("確認した値を採用", async ({assertCurrent, adopt}) => {
    if (!recognitionReview || recognitionReview.order_id !== orderId
        || !recognitionReviewOwnerRef.current || !ownsPageInput(recognitionReviewOwnerRef.current)
        || recognitionReview.source_receipt.workflow_revision !== workflowRevisionRef.current?.revision) {
      throw new Error("入力版が変わりました。セル画像を再取得してください。");
    }
    if (editorVersion("sheet").dirty) throw new Error("未保存のシート編集があります。先に保存してください。");
    const captured = adopt(() => {beginWorkflowEditorEdit("recognition", true); return captureWorkflowInputVersion("recognition");});
    const response = await apiClient.put(`/orders/${orderId}/workflow-v2/recognition-review/accept`,
      {source_receipt: recognitionReview.source_receipt, values: recognitionValues}, workflowMutationConfig(captured));
    assertCurrent();
    adopt(() => {
      if (!adoptOwnWorkflowCommandResponse(response.data, captured)) throw new Error("セル訂正中に入力が変更されました。");
      finishWorkflowEditorEdit("recognition"); setRecognitionReview(null); setRecognitionValues({});
    });
    const identity = recognitionReview.source_receipt.recognition_evidence_run_id;
    if (!identity) throw new Error("確認対象のOCR結果がありません。");
    assertCurrent();
    try {
      await executeWorkflowMutation("ocrSelection", config => apiClient.post(
        `/orders/${orderId}/workflow-v2/ocr-results/${identity}/select`, undefined, config), adopt);
    } catch (error) {
      assertCurrent();
      await refreshAll(() => recognitionReviewOwnerRef.current !== null && ownsPageContext(recognitionReviewOwnerRef.current), null, adopt);
      assertCurrent();
      throw new Error(`確認した値は保存済みですが、正解OCRの選択は完了していません。${formatApiError(error, "選択を再確認してください")}`);
    }
  }, {successMessage: "確認した値を採用し、正解OCRを選択しました", nextStep: 3});

  const recognitionDisplayCells = recognitionReviewMode === "adopt"
    ? recognitionReview?.cells.filter(image => recognitionReview.review_cells?.some(cell => cell.sheet_cell === image.cell)) ?? []
    : recognitionReview?.cells ?? [];

  const canEditRecognitionReview = () => recognitionReview !== null && recognitionReviewOwnerRef.current !== null
    && ownsPageInput(recognitionReviewOwnerRef.current)
    && recognitionReview.source_receipt.workflow_revision === workflowRevisionRef.current?.revision;
  const beginRecognitionEdit = () => {
    if (!canEditRecognitionReview()) return false;
    beginWorkflowEditorEdit("recognition");
    recognitionReviewOwnerRef.current = capturePageOwner();
    return true;
  };

  const closeRecognitionReview = () => {
    if (busy) return;
    if (editorVersion("recognition").dirty && !window.confirm("未保存のセル訂正を破棄しますか？")) return;
    finishWorkflowEditorEdit("recognition");
    setRecognitionReview(null);
    setRecognitionValues({});
  };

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
    }, { replacesInput: true, preservedEditor: "context" });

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

  const applyFacilityTemplateColumnSwap = (leftIndex: number, rightIndex: number) => {
    beginWorkflowEditorEdit("templateColumns");
    setShowFacilityTemplateEditor(true);
    setFacilityTemplateColumnDraft((prev) => swapFacilityTemplateColumns(prev, leftIndex, rightIndex));
    setFacilityTemplateSwapLeft("");
    setFacilityTemplateSwapRight("");
    setFacilityTemplateMessage("施設区分列の並びを入れ替えました。保存するとこの施設のテンプレートに反映されます。");
  };

  const applySelectedFacilityTemplateColumnSwap = () => {
    const leftIndex = Number(facilityTemplateSwapLeft);
    const rightIndex = Number(facilityTemplateSwapRight);
    if (!Number.isInteger(leftIndex) || !Number.isInteger(rightIndex) || leftIndex === rightIndex) {
      setFacilityTemplateMessage("入れ替える2つの列を選択してください。");
      return;
    }
    applyFacilityTemplateColumnSwap(leftIndex, rightIndex);
  };

  const appendFacilityTemplateColumn = () => {
    beginWorkflowEditorEdit("templateColumns");
    setShowFacilityTemplateEditor(true);
    setFacilityTemplateColumnDraft((prev) => reindexFacilityTemplateColumns([...prev, createEmptyFacilityTemplateColumn(prev.length)]));
    setFacilityTemplateMessage("施設区分列を追加しました。保存するとこの施設のテンプレートに反映されます。");
  };

  const deleteFacilityTemplateColumn = (rowIndex: number) => {
    beginWorkflowEditorEdit("templateColumns");
    setShowFacilityTemplateEditor(true);
    setFacilityTemplateColumnDraft((prev) => removeFacilityTemplateColumn(prev, rowIndex));
    setFacilityTemplateMessage("施設区分列を削除しました。保存するとこの施設のテンプレートに反映されます。");
  };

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

  const loadQuadReview = async () => {
    const own=captureQuadOwner(), request=++quadReadGenerationRef.current;
    const current=()=>request===quadReadGenerationRef.current && ownsQuadInput(own);
    if (!own.context.orderId || !own.context.documentId || !ownsQuadContext(own)) {
      if (quadAliveRef.current) setQuadReviewMessage("注文・選択PDF・認証を確認してから再取得してください。");
      return;
    }
    setQuadReviewLoading(true); setQuadReviewMessage("");
    try {
      if (!current()) return;
      const response = await apiClient.get<QuadReviewPayload>(`/orders/${own.context.orderId}/workflow-v2/quad-review`,
        {params:{document_id:own.context.documentId}});
      if (!current()) return;
      const receipt=response.data?.source_receipt;
      const pdf=receipt?.selected_pdf_receipt as Record<string,unknown> | undefined;
      if (response.data?.order_id!==own.context.orderId || !receipt || !pdf
        || pdf.order_id!==own.context.orderId || pdf.document_id!==own.context.documentId
        || !isPositiveWorkflowRevision(receipt.workflow_revision)) {
        throw new Error("4点確認の選択PDFまたはsource receiptを確認できません。");
      }
      quadSourceRef.current={review:response.data,context:own.context,generation:own.generation,auth:own.auth!};
      setQuadReview(response.data);
      const savedQuad = response.data?.saved_override?.quad_px;
      const savedRotation = response.data?.saved_override?.rotation_degrees === 180 ? 180 : 0;
      if (canAdoptReadEditorInput("quad") && Array.isArray(savedQuad) && savedQuad.length===4) {
        if (sameQuadOverrideSource(response.data.saved_override?.source_receipt,receipt))
          setManualQuadPoints(savedRotation === 180 ? [...savedQuad.slice(2), ...savedQuad.slice(0, 2)] : savedQuad);
        else {
          setManualQuadPoints([]);
          setQuadReviewMessage("保存済み4点のPDF・入力の正本を確認できません。保存済み補正点は反映していません。");
        }
      } else if (canAdoptReadEditorInput("quad")) setManualQuadPoints([]);
    } catch (err: any) {
      if (current()) setQuadReviewMessage(formatApiError(err,"4点確認データの取得に失敗しました"));
    } finally {
      if (request===quadReadGenerationRef.current && quadAliveRef.current) setQuadReviewLoading(false);
    }
  };

  const saveQuadAndRerun = async (decision: "approved_estimate" | "manual_override", quadPx: number[][]) => {
    if (!orderId || !Array.isArray(quadPx) || quadPx.length!==4) {
      setQuadReviewMessage("4点が揃っていません。"); return;
    }
    const source=quadSourceRef.current;
    if (!source || source.review!==quadReview || source.generation!==quadContextGenerationRef.current
      || source.context.orderId!==quadContextRef.current.orderId || source.context.documentId!==quadContextRef.current.documentId
      || source.context.route!==quadContextRef.current.route || source.auth!==quadAuth()) {
      setQuadReviewMessage("選択PDFの4点確認source receiptを取得してから保存してください。"); return;
    }
    const receipt=source.review.source_receipt;
    if (!receipt) { setQuadReviewMessage("4点確認source receiptがありません。"); return; }
    if (typeof receipt.geometry_source_digest!=="string" || !receipt.geometry_source_digest) {
      setQuadReviewMessage("4点のgeometry_source_digestが未記録です。補正保存・OCR再実行を停止しています。"); return;
    }
    if (!confirmWorkflowReplacement("quad")) return;
    beginWorkflowEditorEdit("quad", true);
    const captured=captureWorkflowInputVersion("quad"), own=captureQuadOwner();
    const operation=++quadCommandGenerationRef.current;
    ++pageOperationGenerationRef.current;
    captured.operationGeneration=pageOperationGenerationRef.current;
    let busyOwner:number | null=null;
    const current=()=>operation===quadCommandGenerationRef.current && ownsQuadInput(own)
      && captured.operationGeneration===pageOperationGenerationRef.current
      && (busyOwner===null || busyOwner===busyGenerationRef.current);
    const points=quadPx.map(point=>[...point]);
    if (!current()) return;
    setBusy("quad review save"); busyOwner=busyGenerationRef.current; quadBusyOwnerRef.current=busyOwner;
    captured.busyGeneration=busyOwner;
    setError(""); setQuadReviewMessage("");
    try {
      if (captured.revision!==receipt.workflow_revision) throw new Error("4点確認後にworkflow版が変わりました。元の入力は保存していません。");
      if (!current()) return;
      const quadResponse=await apiClient.put(`/orders/${own.context.orderId}/workflow-v2/quad-review`,
        {decision,quad_px:points,source_receipt:receipt,rotation_degrees:effectiveFaxRotation},workflowMutationConfig(captured));
      if (!current()) return;
      if (workflowFromMutationResponse(quadResponse.data)?.revision!==captured.revision!+1)
        throw new Error("4点補正のown revision遷移を確認できません。");
      if (!adoptOwnWorkflowCommandResponse(quadResponse.data,captured))
        throw new Error("4点補正の保存中に注文または入力が変更されました。");
      const ownRevision=workflowFromMutationResponse(quadResponse.data)?.revision;
      if (!isPositiveWorkflowRevision(ownRevision)) throw new Error("4点補正のown revisionを確認できません。");
      const rerunInputVersion={...captured,revision:ownRevision,bootstrap:false};
      if (!current()) return;
      const response=await apiClient.post(`/orders/${own.context.orderId}/workflow-v2/ocr-runs`,
        {stale_action:"retry",force:true,mode:"hakodate",document_id:own.context.documentId,rotation_degrees:effectiveFaxRotation},
        workflowMutationConfig(rerunInputVersion));
      if (!current()) return;
      if (!adoptOwnWorkflowCommandResponse(response.data,rerunInputVersion))
        throw new Error("OCR再実行中に注文または入力が変更されました。");
      finishWorkflowEditorEdit("quad");
      quadSourceRef.current=null;
      retireReplacedWorkflowInput("quad"); invalidateSheetPreSaveChecks();
      setMessage("4点補正を保存し、OCRを再実行中です。完了後に正解OCRを選択してください。");
      setVisibleStep(2);
    } catch (err:any) {
      if (current()) setError(formatApiError(err,"4点補正の保存またはOCR再実行に失敗しました"));
    } finally {
      if (operation===quadCommandGenerationRef.current && busyOwner===busyGenerationRef.current && ownsQuadContext(own)) {
        setBusy(""); quadBusyOwnerRef.current=null;
      }
    }
  };

  const loadAxisReview = async (axis:"header"|"row") => {
    const own=captureAxisOwner(axis), request=++axisReadGenerationRef.current[axis];
    const loading=axis==="header"?setHeaderAxisLoading:setRowAxisLoading;
    const message=axis==="header"?setHeaderAxisMessage:setRowAxisMessage;
    const current=()=>request===axisReadGenerationRef.current[axis] && ownsAxisInput(axis,own);
    if (!current() || !own.context.documentId) {
      if (quadAliveRef.current) message("注文・選択PDF・認証を確認してから再取得してください。");
      return;
    }
    loading(true); message(""); delete axisSourceRef.current[axis];
    try {
      if (!current()) return;
      const response=await apiClient.get<HeaderAxisReviewPayload|RowAxisReviewPayload>(`/orders/${own.context.orderId}/workflow-v2/${axis}-axis-review`,
        {params:{document_id:own.context.documentId},timeout:getHeaderAxisTimeoutMs()});
      if (!current()) return;
      const review=response.data, receipt=review?.source_receipt;
      const pdf=receipt?.selected_pdf_receipt as Record<string,unknown>|undefined;
      if (review?.order_id!==own.context.orderId || !receipt || !pdf || pdf.order_id!==own.context.orderId
        || pdf.document_id!==own.context.documentId || !isPositiveWorkflowRevision(receipt.workflow_revision)) {
        throw new Error("選択PDFのsource_receipt契約を確認できません。補正保存・OCR再実行を停止しています。");
      }
      axisSourceRef.current[axis]={review,own};
      if (axis==="header") setHeaderAxisReview(review as HeaderAxisReviewPayload);
      else setRowAxisReview(review as RowAxisReviewPayload);
      if (canAdoptReadEditorInput(axis)) {
        const saved=axis==="header"?(review as HeaderAxisReviewPayload).saved_override?.corrected_xs:(review as RowAxisReviewPayload).saved_override?.corrected_ys;
        const detected=axis==="header"?(review as HeaderAxisReviewPayload).x_positions:(review as RowAxisReviewPayload).y_positions;
        const validSaved=Array.isArray(saved) && saved.length>=2;
        const validSource=!validSaved || sameQuadOverrideSource(review.saved_override?.source_receipt,receipt);
        const next=validSource?(validSaved?saved:detected):[];
        const points=(Array.isArray(next)?next:[]).map(value=>Number(value)).filter(Number.isFinite);
        if (axis==="header") { setHeaderAxisXs(points); setSelectedHeaderAxisIndex(null); setHeaderAxisAddMode(false); }
        else {
          const rowReview = review as RowAxisReviewPayload;
          const boundaries = validSource ? rowReview.saved_override?.body_day_boundary_indexes ?? rowReview.body_day_boundary_indexes : null;
          setRowDayBoundaries(Array.isArray(rowReview.calendar_days) && rowReview.calendar_days.length > 0
            ? Array.from({length: rowReview.calendar_days.length + 1}, (_, index) => boundaries?.[index]?.toString() ?? "")
            : []);
          setRowAxisYs(points); setSelectedRowAxisIndex(null); setRowAxisAddMode(false);
        }
        if (!validSource) message("保存済み補正のPDF・入力の正本を確認できません。補正点は反映していません。");
      }
    } catch(err:any) { if (current()) message(formatApiError(err,"交点確認データの取得に失敗しました")); }
    finally { if (request===axisReadGenerationRef.current[axis] && quadAliveRef.current) loading(false); }
  };

  const saveAxisAndRerun = async (axis:"header"|"row") => {
    const message=axis==="header"?setHeaderAxisMessage:setRowAxisMessage;
    const review=axis==="header"?headerAxisReview:rowAxisReview;
    const points=[...(axis==="header"?headerAxisXs:rowAxisYs)];
    const source=axisSourceRef.current[axis], receipt=source?.review.source_receipt;
    if (!source || source.review!==review || !receipt || !ownsPageContext(source.own)) {
      message("選択PDFのsource_receiptを取得してから保存してください。"); return;
    }
    if (typeof receipt.geometry_source_digest!=="string" || !receipt.geometry_source_digest) {
      message("交点のgeometry_source_digestが未記録です。補正保存・OCR再実行を停止しています。"); return;
    }
    const coordinateSpace=review?.coordinate_space;
    if (points.length<2 || !coordinateSpace?.width || !coordinateSpace.height) { message("交点または座標系が不足しています。"); return; }
    if (axis === "row" && (!rowAxisReview?.calendar_days?.length
        || rowDayBoundaries.length !== rowAxisReview.calendar_days.length + 1
        || rowDayBoundaries.some(value => !/^\d+$/.test(value)))) {
      message("対象期間の日境界と最終境界を整数で指定してください。"); return;
    }
    if (axis==="header") {
      const expectedCount=getHeaderAxisExpectedCount();
      if (expectedCount>0 && points.length!==expectedCount) {
        message(`原本の縦罫線を確認してください。必要な境界 ${expectedCount} 本 / 現在 ${points.length} 本です。`); return;
      }
    }
    if (!confirmWorkflowReplacement(axis)) return;
    beginWorkflowEditorEdit(axis,true);
    const operation=++pageOperationGenerationRef.current;
    ++axisReadGenerationRef.current[axis];
    if (axis==="header") setHeaderAxisLoading(false); else setRowAxisLoading(false);
    setBusy(`${axis} axis save`);
    const busyOwner=busyGenerationRef.current, captured=captureWorkflowInputVersion(axis), own=captureAxisOwner(axis);
    const current=()=>operation===pageOperationGenerationRef.current && busyOwner===busyGenerationRef.current && ownsAxisInput(axis,own);
    setError(""); message("");
    try {
      if (!current()) return;
      if (captured.revision!==receipt.workflow_revision) throw new Error("交点確認後にworkflow版が変わりました。元の入力は保存していません。");
      const response=await apiClient.put(`/orders/${own.context.orderId}/workflow-v2/${axis}-axis-review`,
        {...(axis==="header"?{corrected_xs:points}:{corrected_ys:points,
          body_day_boundary_indexes:rowDayBoundaries.map(Number), day_labels:rowAxisReview?.calendar_days?.map(day => day.date)}),coordinate_space:coordinateSpace,source_receipt:receipt},
        workflowMutationConfig(captured,{timeout:getHeaderAxisTimeoutMs()}));
      if (!current()) return;
      if (!adoptOwnWorkflowCommandResponse(response.data,captured)) throw new Error("補正保存中に入力が変更されました。");
      const ownRevision=workflowFromMutationResponse(response.data)?.revision;
      if (!isPositiveWorkflowRevision(ownRevision)) throw new Error("補正保存のown revisionを確認できません。");
      const rerunInputVersion={...captured,revision:ownRevision,bootstrap:false};
      if (!current()) return;
      const rerun=await apiClient.post(`/orders/${own.context.orderId}/workflow-v2/ocr-runs`,
        {stale_action:"retry",force:true,mode:"hakodate",document_id:own.context.documentId,rotation_degrees:effectiveFaxRotation},workflowMutationConfig(rerunInputVersion,{timeout:getHeaderAxisTimeoutMs()}));
      if (!current()) return;
      if (!adoptOwnWorkflowCommandResponse(rerun.data,rerunInputVersion)) throw new Error("OCR再実行中に入力が変更されました。");
      finishWorkflowEditorEdit(axis); delete axisSourceRef.current[axis];
      retireReplacedWorkflowInput(axis);
      setSheetAutoEditResult(null); setLocalAnomalyReview(null); setSelectedAnomalyIndex(null); setSelectedAutoEditIndex(null);
      setMessage(axis==="header"?"ヘッダー交点補正を保存し、OCRを再実行しました。":"行境界補正を保存し、OCRを再実行しました。"); setVisibleStep(2);
    } catch(err:any) { if (current()) setError(formatApiError(err,"交点補正の保存またはOCR再実行に失敗しました")); }
    finally { if (operation===pageOperationGenerationRef.current && busyOwner===busyGenerationRef.current && quadAliveRef.current) setBusy(""); }
  };
  const loadHeaderAxisReview = async () => { await loadAxisReview("header"); };
  const saveHeaderAxisAndRerun = async () => { await saveAxisAndRerun("header"); };
  const loadRowAxisReview = async () => { await loadAxisReview("row"); };
  const saveRowAxisAndRerun = async () => { await saveAxisAndRerun("row"); };

  const handleQuadImageClick = (event: MouseEvent<HTMLImageElement>) => {
    if (!manualQuadMode || manualQuadPoints.length >= 4) return;
    const image = event.currentTarget;
    const rect = image.getBoundingClientRect();
    const naturalWidth = image.naturalWidth || rect.width;
    const naturalHeight = image.naturalHeight || rect.height;
    const x = ((event.clientX - rect.left) / rect.width) * naturalWidth;
    const y = ((event.clientY - rect.top) / rect.height) * naturalHeight;
    beginWorkflowEditorEdit("quad");
    setManualQuadPoints((current) => [...current, [Number(x.toFixed(2)), Number(y.toFixed(2))]].slice(0, 4));
  };

  const headerAxisPointerToCanvasX = (event: MouseEvent<SVGSVGElement>) => {
    const svg = event.currentTarget;
    const rect = svg.getBoundingClientRect();
    const cropX0 = Number(headerAxisReview?.crop_box?.[0] || 0);
    const width = Number(headerAxisReview?.image_size?.[0] || rect.width || 1);
    const xInCrop = ((event.clientX - rect.left) / Math.max(rect.width, 1)) * width;
    return Number((cropX0 + xInCrop).toFixed(3));
  };

  const moveHeaderAxis = (index: number, nextX: number) => {
    const canvasWidth = Number(headerAxisReview?.canvas_size?.[0] || headerAxisReview?.coordinate_space?.width || 0);
    beginWorkflowEditorEdit("header");
    setHeaderAxisXs((current) => {
      if (index < 0 || index >= current.length) return current;
      const minX = index > 0 ? current[index - 1] + 1 : 0;
      const maxX = index < current.length - 1 ? current[index + 1] - 1 : canvasWidth || Number.MAX_SAFE_INTEGER;
      const clamped = Math.min(Math.max(nextX, minX), maxX);
      return current.map((value, idx) => (idx === index ? Number(clamped.toFixed(3)) : value));
    });
  };

  const normalizeHeaderAxisXs = (values: number[]) => {
    const canvasWidth = Number(headerAxisReview?.canvas_size?.[0] || headerAxisReview?.coordinate_space?.width || 0);
    const maxX = canvasWidth || Number.MAX_SAFE_INTEGER;
    const sorted = values
      .map((value) => Number(value))
      .filter(Number.isFinite)
      .map((value) => Math.min(Math.max(value, 0), maxX))
      .sort((a, b) => a - b);
    const normalized: number[] = [];
    for (const value of sorted) {
      if (normalized.length && Math.abs(value - normalized[normalized.length - 1]) < 1) continue;
      normalized.push(Number(value.toFixed(3)));
    }
    return normalized;
  };

  const addHeaderAxisAt = (nextX: number) => {
    beginWorkflowEditorEdit("header");
    setHeaderAxisXs((current) => {
      const next = normalizeHeaderAxisXs([...current, nextX]);
      const insertedIndex = next.findIndex((value) => Math.abs(value - Number(nextX)) < 1);
      setSelectedHeaderAxisIndex(insertedIndex >= 0 ? insertedIndex : null);
      return next;
    });
  };

  const deleteSelectedHeaderAxis = () => {
    if (selectedHeaderAxisIndex === null) {
      setHeaderAxisMessage("削除するヘッダー縦軸を選択してください。");
      return;
    }
    beginWorkflowEditorEdit("header");
    setHeaderAxisXs((current) => current.filter((_, idx) => idx !== selectedHeaderAxisIndex));
    setSelectedHeaderAxisIndex(null);
    setHeaderAxisMessage("");
  };

  const resetHeaderAxisXs = () => {
    const detectedXs = (Array.isArray(headerAxisReview?.x_positions) ? headerAxisReview?.x_positions : [])
      .map((value) => Number(value))
      .filter(Number.isFinite);
    beginWorkflowEditorEdit("header");
    setHeaderAxisXs(normalizeHeaderAxisXs(detectedXs));
    setSelectedHeaderAxisIndex(null);
    setHeaderAxisAddMode(false);
    setHeaderAxisMessage("");
  };

  const handleHeaderAxisPointerMove = (event: MouseEvent<SVGSVGElement>) => {
    if (draggingHeaderAxisIndex === null) return;
    moveHeaderAxis(draggingHeaderAxisIndex, headerAxisPointerToCanvasX(event));
  };

  const handleHeaderAxisCanvasClick = (event: MouseEvent<SVGSVGElement>) => {
    if (!headerAxisAddMode) return;
    addHeaderAxisAt(headerAxisPointerToCanvasX(event));
    setHeaderAxisAddMode(false);
  };

  const rowAxisPointerToCanvasY = (event: MouseEvent<SVGSVGElement>) => {
    const svg = event.currentTarget;
    const rect = svg.getBoundingClientRect();
    const height = Number(rowAxisReview?.image_size?.[1] || rect.height || 1);
    return Number((((event.clientY - rect.top) / Math.max(rect.height, 1)) * height).toFixed(3));
  };

  const normalizeRowAxisYs = (values: number[]) => {
    const canvasHeight = Number(rowAxisReview?.canvas_size?.[1] || rowAxisReview?.coordinate_space?.height || 0);
    const maxY = canvasHeight || Number.MAX_SAFE_INTEGER;
    const sorted = values
      .map((value) => Number(value))
      .filter(Number.isFinite)
      .map((value) => Math.min(Math.max(value, 0), maxY))
      .sort((a, b) => a - b);
    const normalized: number[] = [];
    for (const value of sorted) {
      if (normalized.length && value === normalized[normalized.length - 1]) continue;
      normalized.push(value);
    }
    return normalized;
  };

  const moveRowAxis = (index: number, nextY: number) => {
    const canvasHeight = Number(rowAxisReview?.canvas_size?.[1] || rowAxisReview?.coordinate_space?.height || 0);
    beginWorkflowEditorEdit("row");
    setRowAxisYs((current) => {
      if (index < 0 || index >= current.length) return current;
      const minY = index > 0 ? current[index - 1] + 1 : 0;
      const maxY = index < current.length - 1 ? current[index + 1] - 1 : canvasHeight || Number.MAX_SAFE_INTEGER;
      const clamped = Math.min(Math.max(nextY, minY), maxY);
      return current.map((value, idx) => (idx === index ? Number(clamped.toFixed(3)) : value));
    });
  };

  const addRowAxisAt = (nextY: number) => {
    beginWorkflowEditorEdit("row");
    setRowAxisYs((current) => {
      const next = normalizeRowAxisYs([...current, nextY]);
      const insertedIndex = next.findIndex((value) => Math.abs(value - Number(nextY)) < 1);
      setSelectedRowAxisIndex(insertedIndex >= 0 ? insertedIndex : null);
      return next;
    });
    setRowDayBoundaries(current => current.map(() => ""));
    setRowAxisMessage("横線を追加しました。各日の最初の行と最終日の下端を再確認してください。");
  };

  const deleteSelectedRowAxis = () => {
    if (selectedRowAxisIndex === null) {
      setRowAxisMessage("削除する行境界を選択してください。");
      return;
    }
    beginWorkflowEditorEdit("row");
    setRowAxisYs((current) => current.filter((_, idx) => idx !== selectedRowAxisIndex));
    setRowDayBoundaries(current => current.map(() => ""));
    setSelectedRowAxisIndex(null);
    setRowAxisMessage("横線を削除しました。各日の最初の行と最終日の下端を再確認してください。");
  };

  const resetRowAxisYs = () => {
    const detectedYs = (Array.isArray(rowAxisReview?.y_positions) ? rowAxisReview?.y_positions : [])
      .map((value) => Number(value))
      .filter(Number.isFinite);
    beginWorkflowEditorEdit("row");
    setRowAxisYs(normalizeRowAxisYs(detectedYs));
    setRowDayBoundaries(Array.from({length: (rowAxisReview?.calendar_days?.length ?? 0) + 1}, (_, index) => rowAxisReview?.body_day_boundary_indexes?.[index]?.toString() ?? ""));
    setSelectedRowAxisIndex(null);
    setRowAxisAddMode(false);
    setRowAxisMessage("");
  };

  const handleRowAxisPointerMove = (event: MouseEvent<SVGSVGElement>) => {
    if (draggingRowAxisIndex === null) return;
    moveRowAxis(draggingRowAxisIndex, rowAxisPointerToCanvasY(event));
  };

  const handleRowAxisCanvasClick = (event: MouseEvent<SVGSVGElement>) => {
    if (!rowAxisAddMode) return;
    addRowAxisAt(rowAxisPointerToCanvasY(event));
    setRowAxisAddMode(false);
  };

  const runOcr = () =>
    runAction(
      "Step1 OCR run",
      async ({ adopt }) => {
        if (contextFacilityResolution.status !== "ready") {
          throw new Error(canonicalFacilityResolutionMessage(contextFacilityResolution));
        }
        if (!effectiveSelectedDocumentId) throw new Error("選択PDFが未解決です。OCRを開始できません。");
        const payload: Record<string, unknown> = {
          stale_action: "retry",
          mode: ocrRunMode,
          document_id: effectiveSelectedDocumentId,
          ...(ocrRunMode === "hakodate" ? {rotation_degrees: effectiveFaxRotation} : {}),
        };
        if (ocrRunMode === "llm") {
          payload.llm_assist = true;
          payload.prompt_preset = llmPromptPreset;
          payload.ocr_provider = llmProvider;
          if (resolvedLlmModel) {
            payload.ocr_model = resolvedLlmModel;
          }
          if (ocrPrompt.trim()) {
            payload.ocr_prompt = ocrPrompt.trim();
          }
        }
        await executeWorkflowMutation("ocrRun", (config) => apiClient.post(`/orders/${orderId}/workflow-v2/ocr-runs`, {
          ...payload,
        }, config), adopt);
      },
      {
        successMessage: ocrRunMode === "llm" ? "Step1 AI OCR run が開始しました" : "Step1 OCR run が開始しました",
        nextStep: 2,
        replacesInput: true,
      },
    );

  const selectOcr = (ocrResultId: string) =>
    runAction(
      "Step2 OCR select",
      async ({ adopt }) => {
        await executeWorkflowMutation("ocrSelection", (config) => apiClient.post(`/orders/${orderId}/workflow-v2/ocr-results/${ocrResultId}/select`, undefined, config), adopt);
      },
      {
        successMessage: "正解OCRを選択しました",
        nextStep: 3,
        replacesInput: true,
      },
    );

  const deleteOcr = (ocrResultId: string) =>
    runAction("OCR result delete", async ({ adopt }) => {
      await executeWorkflowMutation("ocrDelete", (config) => apiClient.delete(`/orders/${orderId}/workflow-v2/ocr-results/${ocrResultId}`, config), adopt);
    }, { replacesInput: true });

  const resetOcrSelection = () => {
    if (hasUnsavedWorkflowInput()) {
      setError("未保存の編集があります。保存してからOCR選択を解除してください。");
      return;
    }
    if (!orderId || workflowRevisionRef.current === null) return;
    setOcrResetPrompt({orderId,revision:workflowRevisionRef.current,auth:quadAuth()});
  };
  const confirmOcrReset = () => {
    const prompt = ocrResetPrompt;
    setOcrResetPrompt(null);
    if (!prompt || prompt.orderId !== orderId || prompt.revision !== workflowRevisionRef.current || prompt.auth !== quadAuth()) {
      setError("確認中に注文の状態が変わりました。再読込してから確認してください。");
      return;
    }
    if (hasUnsavedWorkflowInput()) {
      setError("未保存の編集があります。保存してからOCR選択を解除してください。");
      return;
    }
    void runAction("OCR selection reset", async ({adopt}) => {
      await executeWorkflowMutation("ocrReset", config => apiClient.post(
        `/orders/${orderId}/workflow-v2/ocr-reset`, undefined, config), adopt);
    }, {replacesInput:true, nextStep:1, successMessage:"履歴を保持してOCR選択を解除し、要確認に戻しました"});
  };
  const restoreOcrSelection = () => {
    if (hasUnsavedWorkflowInput()) {setError("未保存の編集を保存してから選択を復元してください。");return;}
    void runAction("OCR selection restore", async ({adopt}) => {
      await executeWorkflowMutation("ocrRestore", config => apiClient.post(
        `/orders/${orderId}/workflow-v2/ocr-reset/restore`, undefined, config), adopt);
    }, {replacesInput:true,successMessage:"履歴に保持したOCRと保存シートの選択を復元しました"});
  };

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

  const getSheetPayloadForAction = () => flushPendingSheetCellEdits();

  const refreshSheetJsonForDetails = () => {
    const latestSheet = flushPendingSheetCellEdits();
    if (!latestSheet) {
      setError("現在のシート入力を確認できません。JSONは置き換えていません。");
      return;
    }
    setSheetJson(formatJson(latestSheet));
    setSheetJsonStale(false);
  };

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

  const focusSheetInput = (rowIndex: number, colIndex: number) => {
    requestAnimationFrame(() => {
      const selector = `[data-sheet-row="${rowIndex}"][data-sheet-col="${colIndex}"]`;
      const nextInput = document.querySelector<HTMLInputElement>(selector);
      nextInput?.focus();
      nextInput?.select();
    });
  };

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

  const handleSheetInputKeyDown = (event: KeyboardEvent<HTMLInputElement>, rowIndex: number, colIndex: number) => {
    if (event.key !== "Enter" || event.nativeEvent.isComposing) return;
    event.preventDefault();
    const nextRowIndex = rowIndex + 1;
    if (!sheetPayload?.rows[nextRowIndex]) return;
    focusSheetInput(nextRowIndex, colIndex);
  };

  const selectAnomalyWarning = (warning: SheetAnomalyWarning, index: number) => {
    setSelectedAnomalyIndex(index);
    setSelectedAutoEditIndex(null);
    if (typeof warning.row_index === "number" && typeof warning.col_index === "number") {
      setFocusedSheetCell({ rowIndex: warning.row_index, colIndex: warning.col_index });
      focusSheetInput(warning.row_index, warning.col_index);
    }
  };

  const selectAutoEditPatch = (patch: SheetAutoEditPatch, index: number) => {
    setSelectedAutoEditIndex(index);
    setSelectedAnomalyIndex(null);
    if (typeof patch.row_index === "number" && typeof patch.col_index === "number") {
      setFocusedSheetCell({ rowIndex: patch.row_index, colIndex: patch.col_index });
      focusSheetInput(patch.row_index, patch.col_index);
    }
  };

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

  type OwnedSheetJob = NonNullable<typeof sheetAutoEditJobInputRef.current>;
  type SheetJobRead = { job?: SheetAutoEditResult["job"]; result?: SheetAutoEditResult | null; diagnostic?: { error?: string } };
  const readOwnedSheetJob = (expected: OwnedSheetJob) => apiClient.get<SheetJobRead>(
    `/orders/${expected.orderId}/workflow-v2/sheet/auto-edit/${expected.jobId}`,
    {timeout: CANONICAL_SOURCE_READ_TIMEOUT_MS},
  );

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

  const runBagging = () =>
    runAction("Step4 bagging", async ({ adopt }) => {
      if (menuAmountUnresolved) throw new Error(describeWorkflowBlocker(menuAmountBlocker));
      if (pendingQuantities(sheetPayloadRef.current).length) throw new Error(describeWorkflowBlocker("sheet_quantity_review_required"));
      await executeWorkflowMutation("bagging", (config) => apiClient.post(`/orders/${orderId}/workflow-v2/bagging`, undefined, config), adopt);
    }, {
      successMessage: "出力確認を作成しました",
    });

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

  const finalConfirm = () =>
    runAction(
      "Step4 final confirm",
      async ({ adopt, assertCurrent }) => {
        if (workflow?.state === "confirmed") {
          assertCurrent();
          await router.push("/orders");
          return;
        }
        if (menuAmountUnresolved) throw new Error(describeWorkflowBlocker(menuAmountBlocker));
        if (pendingQuantities(sheetPayloadRef.current).length) throw new Error(describeWorkflowBlocker("sheet_quantity_review_required"));
        leavingAfterConfirmRef.current = true;
        let confirmed = false;
        try {
          await executeWorkflowMutation("finalConfirm", (config) => apiClient.post(`/orders/${orderId}/workflow-v2/confirm`, {
            confirmed_by: "operator",
          }, config), adopt);
          confirmed = true;
          assertCurrent();
          if ((await router.push("/orders")) === false) {
            leavingAfterConfirmRef.current = false;
            adopt(() => setDisplayEpoch(epoch => epoch + 1));
          }
        } catch (error) {
          leavingAfterConfirmRef.current = false;
          if (confirmed) adopt(() => setDisplayEpoch(epoch => epoch + 1));
          throw error;
        } finally {
          leavingAfterConfirmRef.current = false;
        }
      },
      {
        successMessage: "注文を確定しました",
        refreshAfter: false,
        replacesInput: true,
      },
    );

  const extractFilename = (contentDisposition?: string | null) => {
    if (!contentDisposition) return "";
    const utfMatch = contentDisposition.match(/filename\*=UTF-8''([^;]+)/i);
    const rawName = utfMatch?.[1] || contentDisposition.match(/filename="?([^";]+)"?/i)?.[1] || "";
    if (!rawName) return "";
    try {
      return decodeURIComponent(rawName);
    } catch {
      return rawName;
    }
  };

  const openOutput = async (path: string, label: string) => {
    const current=beginOutput("download");
    if (!current) return;
    const timestamp = new Date().toLocaleString("ja-JP");
    setDownloadMessage(`${label}のダウンロードを開始します。 (${timestamp})`);
    try {
      const res = await apiClient.get(path, { responseType: "blob" });
      if (!current()) return;
      const contentDisposition = res.headers?.["content-disposition"] || res.headers?.["Content-Disposition"];
      const filename = extractFilename(contentDisposition) || "output";
      const blob = res.data instanceof Blob ? res.data : new Blob([res.data]);
      const url = URL.createObjectURL(blob);
      const link = document.createElement("a");
      link.href = url;
      link.download = filename;
      link.style.display = "none";
      document.body.appendChild(link);
      link.click();
      link.remove();
      setTimeout(() => URL.revokeObjectURL(url), 10000);
      if (current()) setDownloadMessage(`${label}をダウンロードしました。 (${timestamp})`);
    } catch (err: any) {
      if (!current()) return;
      const status = err?.response?.status;
      const suffix = status ? ` (${status})` : "";
      setDownloadMessage(`${label}のダウンロードに失敗しました。${suffix}`);
    }
  };

  const openHtmlOutput = async (path: string, label: string) => {
    const current=beginOutput("download");
    if (!current) return;
    const timestamp = new Date().toLocaleString("ja-JP");
    setDownloadMessage(`${label}を開きます。 (${timestamp})`);
    let win:Window|null=null, popupOwner:ReturnType<typeof captureOutputPopup>|null=null;
    try {
      win=window.open("", "_blank");
      popupOwner=captureOutputPopup(win);
      const res = await apiClient.get(path, { responseType: "text", timeout: 0 });
      if (!current()) return;
      if (!win) {
        setDownloadMessage("ブラウザで新しいタブを許可してください。");
        return;
      }
      if (!popupOwner.current()) return;
      win.document.open();
      win.document.write(String(res.data || ""));
      win.document.close();
      if (current()) setDownloadMessage(`${label}を別タブで開きました。`);
    } catch (err: any) {
      if (!current()) return;
      const status = err?.response?.status;
      const suffix = status ? ` (${status})` : "";
      setDownloadMessage(`${label}を開けませんでした。${suffix}`);
    } finally {
      popupOwner?.release();
    }
  };

  const outputPreviewLabels: Record<OutputPreviewType, string> = {
    labels: "ラベルCSV",
    delivery: "納品書HTML",
    order_form_saved_sheet: "FAX読取シートExcel",
    aggregate: "総量CSV",
  };

  const loadOutputPreview = async (type: OutputPreviewType) => {
    if (!orderId) return;
    const current=beginOutput("preview");
    if (!current) return;
    setOutputPreviewLoading(true);
    setOutputPreview(null);
    setOutputPreviewMessage("プレビューを開いています...");
    let popup: Window | null = null;
    let popupOwner:ReturnType<typeof captureOutputPopup>|null=null;
    const escapeHtml = (value: string) => value
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
    const writePopupMessage = (title: string, message: string) => {
      if (!current() || !popupOwner?.current() || !popup) return;
      const safeTitle = escapeHtml(title);
      const safeMessage = escapeHtml(message);
      popup.document.open();
      popup.document.write(`<!doctype html>
<html lang="ja">
<head>
  <meta charset="utf-8" />
  <title>${safeTitle}</title>
  <style>
    body { background:#f3f1ea; color:#1f2a2a; font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif; margin:0; padding:20px; }
    .message { background:white; border:1px solid #d8d2c4; padding:16px; }
    h1 { font-size:18px; margin:0 0 12px; }
    p { margin:0; white-space:pre-wrap; }
  </style>
</head>
<body>
  <div class="message">
    <h1>${safeTitle}</h1>
    <p>${safeMessage}</p>
  </div>
</body>
</html>`);
      popup.document.close();
      if (current() && popupOwner.current()) popup.focus();
    };
    try {
      popup = window.open("", "_blank", "popup=yes,width=1180,height=840");
      popupOwner=captureOutputPopup(popup);
      if (popup && popupOwner.current()) {
        popup.document.title = `${outputPreviewLabels[type]} プレビュー`;
        popup.document.body.innerHTML = "<p>プレビューを読み込み中...</p>";
      }
      const res = await apiClient.get("/outputs/file-preview", {
        params: { order_id: orderId, type },
        responseType: "text",
      });
      if (!current()) return;
      if (popup) {
        if (!popupOwner.current()) return;
        popup.document.open();
        popup.document.write(String(res.data || ""));
        popup.document.close();
        if (current() && popupOwner.current()) popup.focus();
        if (current()) setOutputPreviewMessage("");
      } else {
        const blob = new Blob([String(res.data || "")], { type: "text/html;charset=utf-8" });
        const url = URL.createObjectURL(blob);
        const link = document.createElement("a");
        link.href = url;
        link.target = "_blank";
        link.rel = "noopener noreferrer";
        document.body.appendChild(link);
        link.click();
        link.remove();
        window.setTimeout(() => URL.revokeObjectURL(url), 10000);
        if (current()) setOutputPreviewMessage("");
      }
    } catch (err: any) {
      if (!current()) return;
      const status = err?.response?.status;
      let data=err?.response?.data;
      if (data instanceof Blob) {
        try { data=await data.text(); } catch { data=""; }
        if (!current()) return;
      }
      let detail = data?.detail || "";
      if (!detail && typeof data === "string") {
        try {
          detail = JSON.parse(data)?.detail || data;
        } catch {
          detail = data;
        }
      }
      detail = detail || err?.message || "";
      const suffix = status ? ` (${status})` : "";
      const message = `${outputPreviewLabels[type]}のプレビュー取得に失敗しました。${suffix}${detail ? `\n${detail}` : ""}`;
      writePopupMessage(`${outputPreviewLabels[type]} プレビュー`, message);
      if (current()) setOutputPreviewMessage(message);
    } finally {
      popupOwner?.release();
      if (current()) setOutputPreviewLoading(false);
    }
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

  return (
    <ThemeProvider theme={sawaTheme}>
    <main className="page workflow-v2-page">
      <header className="hero">
        <div>
          <p className="eyebrow">Workflow V2</p>
          <h1>注文処理 v2</h1>
          <p className="subtle">DB workflow state と artifact lineage だけで step を進めます。</p>
        </div>
        <TopNav />
      </header>

      {sheetDirty ? (
        <p className="workflow-warning">
          シートに未保存の編集があります。再読込やOCR進捗更新では編集中の値を置き換えません。
        </p>
      ) : null}

      <section className="panel state-panel">
        <div className="state-panel-main">
          <p className="eyebrow">注文情報 / 現在状態</p>
          <h2>{currentStateLabel}</h2>
          <p className="subtle">{quantityContentEditable && !workflow?.saved_sheet_id ? "読み取りは完了しています。Step2で読み取り結果を選び、シートを作成して数量を手動修正してください。" : geometryReviewPending ? ocrJobErrorMessage : recognitionReviewPending ? "要確認セルの原画像と読み取り原文をStep2で確認し、空欄または数値を指定してください。" : workflow?.headline || "workflow-v2 を読み込み中です。"}</p>
          {workflow?.recognition_override_invalidation ? <p role="status">
            {({quad: "4点", header_axis: "ヘッダー", row_axis: "行・日境界"} as Record<string, string>)[workflow.recognition_override_invalidation.geometry_kind] ?? "幾何"}補正が変更されたため、以前のセル手入力は履歴に保持し、新しいセルには適用しません。保存済みシートは保持しています。
          </p> : null}
          {workflow?.state === "ocr_failed" ? <div role={geometryReviewPending ? "status" : "alert"}>
            {geometryReviewPending ? <>
              <p>{ocrJobErrorMessage}</p>
              <Button disabled={Boolean(busy)} onClick={() => setVisibleStep(geometryReviewStep)}>原本の位置を確認する</Button>
            </> : <>
            {recognitionReviewPending ? <>
              <p>{ocrJobErrorMessage}</p>
              <p>原画像と読み取り原文を確認し、空欄または数値を指定してください。再実行だけでは同じ箇所で停止する場合があります。</p>
              {workflow.ocr_job?.recognition_review?.count ? <details open>
                <summary>今回のOCRで確認が必要な{workflow.ocr_job.recognition_review.count}セル</summary>
                <ul>{workflow.ocr_job.recognition_review.cells.map(cell => <li key={cell.sheet_cell}>
                  {cell.sheet_cell}:「{cell.raw_text || "空欄"}」— {recognitionReviewReason(cell.reason)}
                </li>)}</ul>
              </details> : null}
              <Button disabled={Boolean(busy)} onClick={() => openRecognitionResume()}>今回のセル画像を確認・訂正</Button>
              <Button disabled={Boolean(busy)} onClick={() => {
                setVisibleStep(2);
                if (workflow.ocr_job?.evidence_run_id) void loadOcrResultDetail(workflow.ocr_job.evidence_run_id).catch((err) => setError(formatApiError(err, "OCR結果詳細の取得に失敗しました")));
              }}>Step2で読み取り結果を確認</Button>
              <details><summary>認識実行時の診断詳細</summary>
                <p>{workflow.ocr_job?.processing_stage}: {workflow.ocr_job?.error_detail || workflowBlockers.join(" / ")}</p>
              </details>
            </> : <p>{workflow.ocr_job?.processing_stage}: {workflow.ocr_job?.error_detail || workflowBlockers.join(" / ")}</p>}
            </>}
            {!recognitionReviewPending && ocrJobRecoveryAction === "review_recognition_cells" ? <Button disabled={Boolean(busy)} onClick={() => openRecognitionResume()}>セル画像を確認・訂正</Button> : null}
            {!recognitionReviewPending && ocrJobRecoveryAction === "review_recognition_cells" ? <Button disabled={Boolean(busy)} onClick={() => openRecognitionResume(undefined, "full_manual/v1")}>すべてのセルを手入力</Button> : null}
            {[
              {stage: "row_day_boundaries", action: "review_row_day_boundaries", step: 1.7, label: "行・日境界の画像を開いて訂正"},
              {stage: "header_boundaries", action: "review_header_boundaries", step: 1.6, label: "ヘッダー境界を訂正"},
              {stage: "quad_estimation", action: "review_or_edit_quad", step: 1.5, label: "表外枠4点を訂正"},
              {stage: "template_resolution", action: "review_facility_template", step: 1, label: "施設テンプレートを確認"},
            ].filter(item => item.stage === workflow.ocr_job?.processing_stage && item.action === workflow.ocr_job?.recovery_action).map(item => (
              <Button key={item.action} type="button" className="btn ghost workflow-ordinary-control" disabled={Boolean(busy)} onClick={() => setVisibleStep(item.step)}>
                {item.label}
              </Button>
            ))}
          </div> : null}
          <Dialog open={ocrResetPrompt !== null} onClose={() => setOcrResetPrompt(null)} fullWidth maxWidth="sm" aria-labelledby="ocr-reset-title">
            <DialogTitle id="ocr-reset-title">OCR選択を解除しますか？</DialogTitle>
            <DialogContent><p>{ocrResetPrompt?.orderId}</p><p>現行のOCR・シート・出力の選択を解除し、要確認に戻します。原本、OCR履歴、保存済みシート、手動編集は削除しません。</p></DialogContent>
            <DialogActions><Button onClick={() => setOcrResetPrompt(null)}>キャンセル</Button><Button disabled={Boolean(busy)} onClick={confirmOcrReset}>履歴を保持して解除する</Button></DialogActions>
          </Dialog>
          <Dialog open={recognitionReview !== null} onClose={closeRecognitionReview} fullWidth maxWidth="md">
            <DialogTitle>{recognitionReviewMode === "adopt" ? "読み取り結果の確認・採用" : "セル画像の確認・訂正"}</DialogTitle>
            <DialogContent>
              <p role="alert">{recognitionReview?.error_detail}</p>
              {recognitionReviewMode === "resume" && recognitionReview?.mode === "diagnostic_subset/v1" ? <p>要確認セルのみ訂正します。認識済み{recognitionReview.retained_cell_count}セルは元の値を保持します。</p> : null}
              <p>未確認 {recognitionDisplayCells.filter(cell => !(cell.cell in recognitionValues)).length} セル</p>
              {recognitionReviewMode === "adopt" ? <Button disabled={Boolean(busy)} onClick={() => {
                const owner = capturePageOwner(), dialogOwner = recognitionReviewOwnerRef.current;
                if (!canEditRecognitionReview()) return;
                if (!window.confirm(`要確認の${recognitionDisplayCells.length}セルをすべて空欄として採用しますか？読み取り原文は履歴に残ります。`)) return;
                if (!ownsPageInput(owner) || recognitionReviewOwnerRef.current !== dialogOwner || !canEditRecognitionReview()) return;
                if (!beginRecognitionEdit()) return;
                setRecognitionValues(Object.fromEntries(recognitionDisplayCells.map(cell => [cell.cell, ""])));
              }}>要確認の全セルを空欄に指定</Button> : null}
              <div style={{display: "grid", gridTemplateColumns: "repeat(auto-fit, minmax(180px, 1fr))", gap: 12}}>
                {recognitionDisplayCells.map(cell => <div key={cell.cell}>
                  <img src={`data:image/png;base64,${cell.image_png_base64}`} alt={`${cell.cell}のFAX原画像`} style={{width: "100%", height: 72, objectFit: "contain"}} />
                  {recognitionReview?.review_cells?.filter(item => item.sheet_cell === cell.cell).map(item =>
                    <p key={item.sheet_cell}>読み取り原文: 「{item.raw_text}」<br />{recognitionReviewReason(item.reason)}</p>)}
                  <TextField label={cell.cell} size="small" value={recognitionValues[cell.cell] ?? ""} disabled={Boolean(busy)}
                    slotProps={{htmlInput: {inputMode: "numeric", pattern: "[0-9]*"}}}
                    onChange={event => {const value=event.target.value; if (/^[0-9]*$/.test(value) && beginRecognitionEdit()) {setRecognitionValues(current => ({...current, [cell.cell]: value}));}}} />
                  <label><Checkbox size="small" disabled={Boolean(busy)} checked={recognitionValues[cell.cell] === ""}
                    onChange={event => {if (!beginRecognitionEdit()) return; const checked=event.target.checked; setRecognitionValues(current => {const next={...current}; if(checked) next[cell.cell]=""; else delete next[cell.cell]; return next;});}} />空欄</label>
                </div>)}
              </div>
            </DialogContent>
            <DialogActions>
              <Button disabled={Boolean(busy)} onClick={closeRecognitionReview}>閉じる</Button>
              <Button disabled={Boolean(busy) || !recognitionDisplayCells.length || recognitionDisplayCells.some(cell => !(cell.cell in recognitionValues))} onClick={() => {
                if (!canEditRecognitionReview()) {setError("入力版が変わりました。セル画像を再取得してください。"); return;}
                return recognitionReviewMode === "adopt" ? acceptRecognitionReview() : saveRecognitionReview();
              }}>{recognitionReviewMode === "adopt" ? "確認した値を採用して次へ" : "手入力を保存"}</Button>
            </DialogActions>
          </Dialog>
          {selectedOcr?.selectable === true && selectedOcr.recognition_acceptance ? <p>読み取り結果は利用者確認済みです。以下は認識実行時のジョブ履歴です。</p> : null}
          {quantityContentEditable && !workflow?.saved_sheet_id ? <Button className="btn ghost workflow-ordinary-control" disabled={Boolean(busy)} onClick={() => setVisibleStep(2)}>Step2でシートを作成</Button> : null}
          {commonJobStatus ? recognitionReviewPending || quantityContentEditable || geometryReviewPending ? <details><summary>認識ジョブの履歴</summary><JobStatus job={commonJobStatus} showDetails /></details> : <JobStatus job={commonJobStatus} showDetails /> : <span>ジョブ記録未取得</span>}
          {workflow?.state === "ocr_running" ? (
            <p className="ocr-progress-inline">OCR進捗: {formatOcrProgress(workflow)}</p>
          ) : null}
        </div>
        <div className="summary-grid summary-grid--compact summary-grid--order-info">
          <div className="summary-primary-card">
            <span className="field-label">注文 / 状態</span>
            <p className="summary-value">{orderId || "-"}</p>
            <p className="summary-subline">{currentStateLabel}</p>
          </div>
          <div className="summary-primary-card">
            <span className="field-label">施設</span>
            <p className="summary-value">{workflowFacilityLabel}</p>
          </div>
          <div className="summary-primary-card">
            <span className="field-label">週次 / テンプレート</span>
            <p className="summary-value">
              {formatWeekLabel(weekValueFromRange(workflow?.week_start, workflow?.week_end)) || "未設定"}
            </p>
            <p className="summary-subline">{workflow?.template_id || "施設設定から自動解決"}</p>
          </div>
          <div className="summary-primary-card">
            <span className="field-label">OCR</span>
            <p className="summary-value">{inspection?.ocr_result_count ?? ocrResults.length}件 / {quantityContentEditable ? "読み取り完了" : recognitionReviewPending ? "読み取り結果の確認待ち" : formatOcrProgress(workflow)}</p>
            <p className="summary-subline">処理時間: {formatElapsedSeconds(workflow?.ocr_job?.elapsed_seconds)}</p>
          </div>
          <div className="summary-primary-card">
            <span className="field-label">OCR開始 / 更新</span>
            <p className="summary-value">{formatDateTime(workflow?.ocr_job?.started_at)}</p>
            <p className="summary-subline">{formatDateTime(workflow?.ocr_job?.finished_at || workflow?.ocr_job?.updated_at)}</p>
          </div>
          <div className="summary-primary-card">
            <span className="field-label">シート最終保存</span>
            <p className="summary-value">{formatDateTime(inspection?.saved_sheet?.edited_at || inspection?.saved_sheet?.created_at)}</p>
          </div>
          <div className="summary-primary-card">
            <span className="field-label">FAX version</span>
            <p className="summary-value">{faxVersionLabel}</p>
            <p className="summary-subline">{formatDateTime(currentFaxVersion?.received_at || null)}</p>
          </div>
        </div>
        <div className="state-actions">
          <Button className="btn ghost workflow-ordinary-control" type="button" onClick={() => void refreshAll()} disabled={Boolean(busy)}>
            再読込
          </Button>
          {canReviewQuad ? (
            <Button className="btn ghost workflow-ordinary-control" type="button" onClick={() => setVisibleStep(1.5)} disabled={Boolean(busy)}>
              4点確認/補正
            </Button>
          ) : null}
          {orderId ? (
            <>
              <Link className="ghost-link" href={`/orders/${orderId}/inspection-v2`} onNavigate={event => { if (!navigation.allow(`/orders/${orderId}/inspection-v2`)) event.preventDefault(); }}>
                確認専用ページ
              </Link>
              <Link className="ghost-link" href="/orders" onNavigate={event => { if (!navigation.allow("/orders")) event.preventDefault(); }}>
                注文一覧へ戻る
              </Link>
            </>
          ) : null}
        </div>
      </section>

      {message ? <div className="notice success">{message}</div> : null}
      {error ? <div className="notice error">{error}</div> : null}
      {sheetConflict?.orderId === orderId && sheetConflict.documentId === effectiveSelectedDocumentId ? (
        <section className="notice warning" aria-label="編集中と最新保存の差分">
          <strong>編集中と最新保存の差分{sheetConflict.revision !== null ? `（最新版 ${sheetConflict.revision}）` : ""}</strong>
          <ul>{sheetConflict.details.map((detail, index) => <li key={index}>{detail}</li>)}</ul>
          <a href={router.asPath} target="_blank" rel="noopener noreferrer">最新の注文を別タブで開く</a>
        </section>
      ) : null}
      {ocrJobErrorMessage && (workflow?.ocr_job?.status === "failed" || ocrBindingError) ? (
        <div className={recognitionReviewPending || geometryReviewPending ? "notice warning" : "notice error"}>
          {geometryReviewPending ? <><strong>原本の位置確認待ち</strong> {ocrJobErrorMessage}</> : recognitionReviewPending ? <><strong>読み取り結果の確認待ち</strong><details><summary>認識実行時のエラー詳細</summary>{ocrJobErrorMessage}</details></> : <><strong>{ocrBindingError ? "OCR参照エラー:" : "OCR失敗:"}</strong> {ocrJobErrorMessage}</>}
          {ocrJobRecoveryAction === "review_or_edit_quad" ? (
            <span>
              {" "}Step1.5で推定4点を確認してください。
              <Button className="inline-action-btn workflow-ordinary-control" type="button" onClick={() => setVisibleStep(1.5)}>
                4点を確認/補正
              </Button>
            </span>
          ) : null}
        </div>
      ) : null}
      {visibleWorkflowBlockers.length ? (
        <div className="notice error">
          {visibleWorkflowBlockers.map(describeWorkflowBlocker).join(" / ")}
          {menuAmountResolution?.affected_lines.map((line, index) => (
            <div key={`${line.line_id || "line"}-${index}`}>
              {[line.date, line.daypart, line.menu_name, line.diet_type, line.area_id].filter(Boolean).join(" / ")}
              {` (${line.unresolved_fields.join(", ")})`}
            </div>
          ))}
          {visibleWorkflowBlockers.includes("menu_amount_unresolved") ? (() => {
            const rawMonthSource = String(
              effectiveWeekStart
                || workflow?.week_start
                || menuAmountResolution?.affected_lines?.[0]?.date
                || "",
            ).slice(0, 7);
            const menuTargetMonth = /^\d{4}-\d{2}$/.test(rawMonthSource) ? rawMonthSource : "";
            return (
              <div style={{ display: "flex", flexWrap: "wrap", gap: "12px", marginTop: "8px" }}>
                {menuTargetMonth ? (
                  <Link className="ghost-link" href={`/menus/${menuTargetMonth}`}>
                    {`月次メニュー(${menuTargetMonth})で登録`}
                  </Link>
                ) : null}
                <Link className="ghost-link" href="/menu-masters">
                  メニューマスターで登録
                </Link>
                <Link className="ghost-link" href="/menu-rules">
                  メニュールールで設定
                </Link>
              </div>
            );
          })() : null}
        </div>
      ) : null}

      <nav className="step-nav" aria-label="workflow steps">
        {stepLabels.map((item) => (
          <Button
            key={item.step}
            className={(`step-nav-btn ${visibleStep === item.step ? "active" : ""}`) + " workflow-ordinary-control"}
            type="button"
            onClick={() => setVisibleStep(item.step)}
          >
            <span>Step{item.step}</span>
            <strong>{item.label}</strong>
          </Button>
        ))}
      </nav>

      {workflowInputReady ? <section className="step-page">
        {visibleStep === 1 ? (
        <section className="panel">
          <p className="step-tag">Step1</p>
          <header className="panel-header">
            <div>
              <h2>注文書 (FAX PDF)</h2>
              <p className="subtle">原本PDFを確認し、施設と週設定を完了してください。OCR再実行は選択中のFAX PDFを入力にします。</p>
            </div>
            {pdfUrl ? (
              <a className="ghost-link" href={pdfUrl} target="_blank" rel="noreferrer">
                原本を開く
              </a>
            ) : (
              <span className="subtle">{pdfError || "PDFを読み込み中..."}</span>
            )}
          </header>
          <div className="step1-facility-block">
            {documentVersionOptions.length > 1 ? (
              <label className="field">
                <span className="field-label">OCR入力にするFAX PDF</span>
                <NativeSelect disableUnderline
                  className="input workflow-ordinary-control"
                  value={effectiveSelectedDocumentId}
                  onChange={(event) => {
                    if (!confirmWorkflowReplacement()) return;
                    setQuadReview(null);
                    setManualQuadPoints([]);
                    setSelectedDocumentId(event.target.value);
                  }}
                  disabled={Boolean(busy)}
                >
                  {documentVersionOptions.map((version) => {
                    const docId = String(version.document_id || "").trim();
                    const versionLabel = version.version_no ? `FAX v${version.version_no}` : "FAX";
                    const currentLabel = version.is_current ? " / 現行" : "";
                    return (
                      <option key={docId} value={docId}>
                        {versionLabel}{currentLabel} / 受信 {formatDateTime(version.received_at || null)}
                      </option>
                    );
                  })}
                </NativeSelect>
                <span className="subtle">選択中: {selectedFaxVersionLabel}。このPDFを表示し、OCR再実行の入力にも使います。</span>
              </label>
            ) : null}
            {orderDetail?.versions_next_before_id ? (
              <Button type="button" disabled={faxHistoryLoading || Boolean(busy)}
                onClick={() => void loadFaxHistoryPage()}>{faxHistoryLoading ? "取得中..." : "過去のFAXを表示"}</Button>
            ) : null}
            <div className="step1-current-strip">
              <div className="step1-current-pills">
                <span>現在: {workflowFacilityLabel}</span>
                <span>{formatWeekLabel(weekValueFromRange(workflow?.week_start, workflow?.week_end)) || "週未設定"}</span>
                <span>{workflow?.template_id || "テンプレートは施設設定から自動解決"}</span>
              </div>
              <div className="step1-selection-summary">
                <strong>選択中: {contextFacilityLabel}</strong>
                <span>{formatWeekLabel(selectedWeekValue || "") || "週未選択"}</span>
              </div>
            </div>
            <div className="step1-control-grid">
              <div className="step1-control-column">
                {contextSuggestion ? (
                  <div className="context-suggestion-card compact">
                    <div>
                      <span className="field-label">PDF自動推定候補</span>
                      <h3>
                        {contextSuggestion.facility_name || contextSuggestion.facility_id || "施設未推定"}
                        {contextSuggestion.facility_id && contextSuggestion.facility_name ? ` (${contextSuggestion.facility_id})` : ""}
                      </h3>
                      <p className="subtle">
                        週次: {contextSuggestionWeekLabel(contextSuggestion)}
                        {contextSuggestion.confidence ? ` / confidence ${contextSuggestion.confidence}` : ""}
                        {contextSuggestion.source ? ` / ${contextSuggestion.source}` : ""}
                      </p>
                      {Array.isArray(contextSuggestion.date_hints) && contextSuggestion.date_hints.length ? (
                        <p className="subtle">日付候補: {contextSuggestion.date_hints.slice(0, 6).join(" / ")}</p>
                      ) : null}
                      {Array.isArray(contextSuggestion.facility_candidates) && contextSuggestion.facility_candidates.length ? (
                        <ul className="context-suggestion-candidates">
                          {contextSuggestion.facility_candidates.slice(0, 2).map((candidate, index) => (
                            <li key={`facility-suggestion-${index}`}>{formatFacilityCandidate(candidate)}</li>
                          ))}
                        </ul>
                      ) : null}
                    </div>
                    <Button className="btn secondary workflow-ordinary-control" type="button" onClick={applyContextSuggestion} disabled={Boolean(busy)}>
                      推定を反映
                    </Button>
                  </div>
                ) : (
                  <div className="context-suggestion-card compact muted">
                    <div>
                      <span className="field-label">PDF自動推定候補</span>
                      <p className="subtle">推定候補はありません。PDFを見て施設と週を選択してください。</p>
                    </div>
                  </div>
                )}
                <label className="field">
                  <span className="field-label">施設 (Step1 必須)</span>
                  <NativeSelect disableUnderline
                    className="input workflow-ordinary-control"
                    value={contextFacilityResolution.status === "ready" ? contextForm.facility_id : ""}
                    onChange={(event) => {
                      const facilityId = event.target.value;
                      if (!facilityId) {
                        beginWorkflowEditorEdit("context");
                        setContextForm((current) => ({ ...current, facility_id: "" }));
                        return;
                      }
                      applyCanonicalFacilityContext(facilityId);
                    }}
                    disabled={facilityOptionsLoading || Boolean(busy)}
                  >
                    <option value="">施設を選択</option>
                    {facilityOptions.map((option) => (
                      <option key={option.id} value={option.id}>
                        {formatFacilityLabel(option)}
                      </option>
                    ))}
                  </NativeSelect>
                  {facilityOptionsError ? (
                    <span className="subtle">{facilityOptionsError}</span>
                  ) : facilityOptionsLoading ? (
                    <span className="subtle">施設一覧を取得中...</span>
                  ) : null}
                  {contextFacilityResolution.status !== "ready" && contextForm.facility_id ? (
                    <span className="workflow-warning">{canonicalFacilityResolutionMessage(contextFacilityResolution)}</span>
                  ) : null}
                </label>
              </div>
              <div className="step1-control-column">
                <label className="field">
                  <span className="field-label">週 (Step1 必須)</span>
                  <NativeSelect disableUnderline
                    className="input workflow-ordinary-control"
                    value={weekDraft}
                    onChange={(event) => applyWeekValue(event.target.value)}
                    disabled={weekOptionsLoading || Boolean(busy)}
                  >
                    <option value="">週を選択</option>
                    {isConcreteWeekValue(weekDraft) && !weekOptions.some((option) => option.week_id === weekDraft) ? (
                      <option value={weekDraft}>{formatWeekLabel(weekDraft) || weekDraft} (現在値)</option>
                    ) : null}
                    {weekOptions.map((option) => (
                      <option key={option.week_id} value={option.week_id}>
                        {option.label}
                      </option>
                    ))}
                  </NativeSelect>
                  {weekOptionsError ? (
                    <span className="subtle">{weekOptionsError}</span>
                  ) : weekOptionsLoading ? (
                    <span className="subtle">週候補を取得中...</span>
                  ) : (
                    <span className="subtle">日曜から土曜の固定週を表示します。</span>
                  )}
                </label>
                <details
                  className="exception-range-details"
                  open={showExceptionRange}
                  onToggle={(event) => setShowExceptionRange(event.currentTarget.open)}
                >
                  <summary>例外範囲を指定する</summary>
                  <div className="step1-week-range">
                    <div className="summary-actions compact">
                      <Input disableUnderline
                        className="input workflow-ordinary-control"
                        type="date"
                        value={customWeekRangeStart}
                        onChange={(event) => setCustomWeekRangeStart(event.target.value)}
                        disabled={Boolean(busy)}
                      />
                      <Input disableUnderline
                        className="input workflow-ordinary-control"
                        type="date"
                        value={customWeekRangeEnd}
                        onChange={(event) => setCustomWeekRangeEnd(event.target.value)}
                        disabled={Boolean(busy)}
                      />
                      <Button type="button" className="btn secondary workflow-ordinary-control" onClick={applyCustomWeekRange} disabled={Boolean(busy)}>
                        反映
                      </Button>
                    </div>
                    {selectedWeekValue ? (
                      <span className="subtle">設定予定: {formatWeekLabel(selectedWeekValue) || selectedWeekValue}</span>
                    ) : null}
                  </div>
                </details>
              </div>
            </div>
            <div className="step1-action-row">
              <Button className="btn primary workflow-ordinary-control" type="button" onClick={confirmContext} disabled={Boolean(busy || !contextReady || facilityTemplateMissing)}>
                {facilityTemplateMissing ? "先にテンプレート登録" : contextReady ? "設定を保存" : "施設と週を選択"}
              </Button>
              <label className="toolbar-field expanded-cell-toggle">
                <span>拡大セルコピー</span>
                <NativeSelect disableUnderline className="workflow-ordinary-control"
                  value={expandedCellCopyMode}
                  onChange={(event) => void updateExpandedCellCopyMode(event.target.value as ExpandedCellCopyMode)}
                  disabled={Boolean(busy || expandedCellCopySaving || !workflow?.order_id)}
                >
                  <option value="auto">自動</option>
                  <option value="enabled">ON</option>
                  <option value="disabled">OFF</option>
                </NativeSelect>
              </label>
              <label className="toolbar-field ocr-mode-field">
                <span>OCR実行方式</span>
                <NativeSelect disableUnderline className="workflow-ordinary-control" value={ocrRunMode} onChange={(event) => { ++workingInputGenerationRef.current; setOcrRunMode(event.target.value as OcrRunMode); }} disabled={Boolean(busy)}>
                  <option value="hakodate">箱館方式</option>
                  <option value="llm">AIに任せる</option>
                </NativeSelect>
              </label>
              <label>
                <input type="checkbox" checked={effectiveFaxRotation === 180}
                  disabled={Boolean(busy || !effectiveSelectedDocumentId || ocrRunMode !== "hakodate")}
                  onChange={(event) => { ++workingInputGenerationRef.current; setFaxRotation(event.target.checked ? 180 : 0); }} />
                FAXを上下反転（180度回転・箱館方式）
              </label>
              <Button
                className="btn workflow-ordinary-control"
                type="button"
                onClick={runOcr}
                disabled={Boolean(
                  busy
                  || !workflowContextConfirmed
                  || contextFacilityResolution.status !== "ready"
                  || !facilityTemplateReadyForOcr
                  || ocrPrerequisiteBlockers.length > 0
                  || (ocrRunMode === "llm" && llmProvider === "gemini" && llmModelMode === "other" && !llmCustomModel.trim())
                )}
              >
                OCRを実行
              </Button>
              <Button type="button" className="btn ghost workflow-ordinary-control"
                disabled={Boolean(busy) || !workflow?.revision || workflow?.state === "ocr_running"}
                onClick={resetOcrSelection}>OCR選択を解除</Button>
            </div>
            {workflow?.ocr_reset && !workflow.selected_ocr_result_id ? (
              <p role="status">OCR選択を解除済みです。以前のOCR候補と保存済みシートは履歴に保持しています。
                <Link href={`/orders/${orderId}/inspection-v2`}>OCR履歴を確認</Link>
                <Button disabled={Boolean(busy)} onClick={restoreOcrSelection}>解除を取り消す</Button>
              </p>
            ) : null}
            {!facilityTemplateReadyForOcr && contextForm.facility_id ? (
              <p className="workflow-warning">
                {facilityTemplateMissing
                  ? "施設テンプレートが未登録です。OCR実行前に帳票レイアウトを登録してください。"
                  : facilityTemplateStatus.error
                    ? `施設テンプレートの取得に失敗しました: ${facilityTemplateStatus.error}`
                  : facilityTemplateColumnsUnresolved
                    ? "施設テンプレートの列定義が未解決です。OCR実行前に施設区分列を確認してください。"
                    : facilityTemplateDirty
                      ? "施設区分列に未保存の変更があります。保存してからOCRを実行してください。"
                      : "施設テンプレートを確認してからOCRを実行してください。"}
              </p>
            ) : null}
            {contextFacilityResolution.status !== "ready" ? (
              <p className="workflow-warning">{canonicalFacilityResolutionMessage(contextFacilityResolution)}</p>
            ) : null}
            {ocrRunMode === "llm" ? (
              <div className="ocr-run-options compact">
                <label className="toolbar-field">
                  <span>自動調整プリセット</span>
                  <NativeSelect disableUnderline className="workflow-ordinary-control" value={llmPromptPreset} onChange={(event) => { ++workingInputGenerationRef.current; setLlmPromptPreset(event.target.value as LlmPromptPreset); }} disabled={Boolean(busy)}>
                    {(Object.keys(llmPromptPresetLabels) as LlmPromptPreset[]).map((preset) => (
                      <option key={preset} value={preset}>{llmPromptPresetLabels[preset]}</option>
                    ))}
                  </NativeSelect>
                </label>
                <label className="toolbar-field">
                  <span>AIエンジン</span>
                  <NativeSelect disableUnderline className="workflow-ordinary-control" value={llmProvider} onChange={(event) => { ++workingInputGenerationRef.current; setLlmProvider(event.target.value); }} disabled={Boolean(busy)}>
                    <option value="openai">OpenAI</option>
                    <option value="gemini">Gemini</option>
                  </NativeSelect>
                </label>
                {llmProvider === "gemini" ? (
                  <label className="toolbar-field">
                    <span>Geminiモデル</span>
                    <NativeSelect disableUnderline className="workflow-ordinary-control" value={llmModelMode} onChange={(event) => { ++workingInputGenerationRef.current; setLlmModelMode(event.target.value as "flash" | "pro" | "other"); }} disabled={Boolean(busy)}>
                      <option value="flash">Flash</option>
                      <option value="pro">Pro</option>
                      <option value="other">カスタム</option>
                    </NativeSelect>
                  </label>
                ) : null}
                {llmProvider === "gemini" && llmModelMode === "other" ? (
                  <Input disableUnderline
                    className="compact-input llm-model-input workflow-ordinary-control"
                    value={llmCustomModel}
                    onChange={(event) => { ++workingInputGenerationRef.current; setLlmCustomModel(event.target.value); }}
                    placeholder="gemini model"
                  />
                ) : null}
                <details className="inline-details">
                  <summary>AI追加指示（任意）</summary>
                  <Input disableUnderline multiline
                    className="ocr-llm-prompt-textarea workflow-ordinary-control"
                    value={ocrPrompt}
                    onChange={(event) => { ++workingInputGenerationRef.current; setOcrPrompt(event.target.value); }}
                    placeholder="例: 読みづらい手書き数量は前後セルの連続性を見て補完する"
                  />
                </details>
              </div>
            ) : null}
            <p className="subtle">
              拡大セルコピーは、merged cell施設で同じ食区分内へ数量を反映する設定です。自動は施設テンプレート設定に従います。
            </p>
            {contextForm.facility_id ? (
              <div className={`facility-template-resolution ${facilityTemplateReadyForOcr ? "resolved" : "blocked"}`}>
                <div className="facility-template-resolution-copy">
                  <strong>施設テンプレート登録</strong>
                  <p>
                    {facilityTemplateStatus.loading
                      ? "施設テンプレート設定を確認中です。"
                      : facilityTemplateStatus.error
                        ? "施設テンプレート設定を取得できませんでした。未登録かどうかは未確認です。"
                      : facilityTemplateStatus.templateId
                        ? `登録済み: ${facilityTemplateStatus.facilityTemplateId || contextFacilityLabel}`
                        : "この施設には帳票レイアウトが登録されていません。未登録のままOCRは実行できません。"}
                  </p>
                  {facilityTemplateStatus.templateId ? (
                    <p className="subtle">
                      帳票レイアウト: {facilityTemplateStatus.templateId}
                    </p>
                  ) : null}
                  {selectedFacility ? (
                    <p className="subtle">対象施設: {formatFacilityLabel(selectedFacility)}</p>
                  ) : null}
                  {facilityTemplateQuantitySummary.length ? (
                    <p className="subtle">OCR前確認: {facilityTemplateQuantitySummary.join(" / ")}</p>
                  ) : null}
                  {facilityTemplateStatus.error ? <p className="subtle">{facilityTemplateStatus.error}</p> : null}
                </div>
                {facilityTemplateMissing ? (
                  <div className="facility-template-register">
                    <p className="workflow-warning">施設設定の JSON 正本に帳票テンプレートがありません。候補からの補完は行わず、設定を完了するまで OCR は実行できません。</p>
                    <Link className="btn primary" href={`/facilities/${encodeURIComponent(contextForm.facility_id)}`} onNavigate={event => { if (!navigation.allow(`/facilities/${encodeURIComponent(contextForm.facility_id)}`)) event.preventDefault(); }}>
                      施設設定を開く
                    </Link>
                  </div>
                ) : null}
              </div>
            ) : null}
            {contextForm.facility_id && !facilityTemplateMissing ? (
              <div className="facility-template-editor">
                <div className="facility-template-editor-header">
                  <div>
                    <strong>施設区分列</strong>
                    <p className="subtle">
                      施設テンプレートと連動する数量列定義です。現在: {facilityTemplateQuantitySummary.length ? facilityTemplateQuantitySummary.join(" / ") : "未設定"}
                    </p>
                  </div>
                  <div className="row-actions">
                    <Button className="btn ghost workflow-ordinary-control" type="button" onClick={() => setShowFacilityTemplateEditor((current) => !current)}>
                      {showFacilityTemplateEditor ? "列設定を閉じる" : "列設定を確認/修正"}
                    </Button>
                    <Button
                      className="btn primary workflow-ordinary-control"
                      type="button"
                      onClick={saveFacilityTemplateColumns}
                      disabled={Boolean(busy || facilityTemplateSaving || !facilityTemplateDirty || !facilityTemplateColumnDraft.length)}
                    >
                      {facilityTemplateSaving ? "保存中..." : "施設区分列を保存"}
                    </Button>
                  </div>
                </div>
                {facilityTemplateMessage ? <p className="subtle">{facilityTemplateMessage}</p> : null}
                {showFacilityTemplateEditor ? (
                  <div className="facility-template-editor-body">
                    <div className="facility-template-callout">
                      <p>
                        表示名・役割・上段ヘッダー・並びだけを設定します。内部名・区分・エリアは保存時に表示名から自動生成します。
                        保存するとこの施設全体のテンプレート列定義を更新します。既存OCR結果・保存シート・袋分け・出力は破棄され、Step1からOCR再実行になります。
                      </p>
                    </div>
                    <div className="facility-template-actions">
                      <NativeSelect disableUnderline
                        className="input workflow-ordinary-control"
                        value={facilityTemplateSwapLeft}
                        onChange={(event) => setFacilityTemplateSwapLeft(event.target.value)}
                      >
                        <option value="">入替元</option>
                        {facilityTemplateColumnDraft.map((column, idx) => (
                          <option key={`template-swap-left-${idx}`} value={String(column.index)}>
                            {column.index + 1}: {column.header || column.name || column.role}
                          </option>
                        ))}
                      </NativeSelect>
                      <NativeSelect disableUnderline
                        className="input workflow-ordinary-control"
                        value={facilityTemplateSwapRight}
                        onChange={(event) => setFacilityTemplateSwapRight(event.target.value)}
                      >
                        <option value="">入替先</option>
                        {facilityTemplateColumnDraft.map((column, idx) => (
                          <option key={`template-swap-right-${idx}`} value={String(column.index)}>
                            {column.index + 1}: {column.header || column.name || column.role}
                          </option>
                        ))}
                      </NativeSelect>
                      <Button className="btn ghost workflow-ordinary-control" type="button" onClick={applySelectedFacilityTemplateColumnSwap}>
                        列を入れ替える
                      </Button>
                      <Button className="btn ghost workflow-ordinary-control" type="button" onClick={appendFacilityTemplateColumn}>
                        列を追加
                      </Button>
                    </div>
                    <div className="facility-template-table-wrap">
                      <table className="facility-template-table">
                        <thead>
                          <tr>
                            <th>#</th>
                            <th>役割</th>
                            <th>表示名</th>
                            <th>上段ヘッダー</th>
                            <th>操作</th>
                          </tr>
                        </thead>
                        <tbody>
                          {facilityTemplateColumnDraft.map((column, idx) => {
                            return (
                              <tr key={`facility-template-column-${column.index}-${idx}`}>
                                <td>{idx + 1}</td>
                                <td>
                                  <NativeSelect disableUnderline
                                    className="input workflow-ordinary-control"
                                    value={column.role}
                                    onChange={(event) => updateFacilityTemplateColumn(idx, "role", event.target.value)}
                                  >
                                    {columnRoleOptions.map((option) => (
                                      <option key={option.value} value={option.value}>{option.label}</option>
                                    ))}
                                  </NativeSelect>
                                </td>
                                <td>
                                  <Input disableUnderline
                                    className="input workflow-ordinary-control"
                                    value={column.header || ""}
                                    onChange={(event) => updateFacilityTemplateColumn(idx, "header", event.target.value)}
                                    placeholder="表示名"
                                  />
                                </td>
                                <td>
                                  <Input disableUnderline
                                    className="input workflow-ordinary-control"
                                    value={column.header_group || ""}
                                    onChange={(event) => updateFacilityTemplateColumn(idx, "header_group", event.target.value)}
                                    placeholder="空欄なら1段"
                                    disabled={!isQuantityRole(column.role)}
                                  />
                                </td>
                                <td>
                                  <div className="facility-template-row-actions">
                                    <Button className="btn ghost workflow-ordinary-control" type="button" onClick={() => applyFacilityTemplateColumnSwap(idx, idx - 1)} disabled={idx <= 0}>
                                      前へ
                                    </Button>
                                    <Button className="btn ghost workflow-ordinary-control" type="button" onClick={() => applyFacilityTemplateColumnSwap(idx, idx + 1)} disabled={idx >= facilityTemplateColumnDraft.length - 1}>
                                      次へ
                                    </Button>
                                    <Button className="btn danger workflow-ordinary-control" type="button" onClick={() => deleteFacilityTemplateColumn(idx)}>
                                      削除
                                    </Button>
                                  </div>
                                </td>
                              </tr>
                            );
                          })}
                        </tbody>
                      </table>
                    </div>
                  </div>
                ) : null}
              </div>
            ) : null}
            {!workflow?.facility_id || !workflow?.week_start || !workflow?.week_end ? (
              <div className="warning-banner">
                {!workflow?.facility_id ? <p>この注文は施設が未設定です。OCR実行前に施設設定が必要です。</p> : null}
                {!workflow?.week_start || !workflow?.week_end ? <p>この注文は週が未設定です。OCR実行前に週設定が必要です。</p> : null}
              </div>
            ) : null}
          </div>
          <div className="pdf-preview-panel">
            <div className="pdf-preview-header">
              <div>
                <h3>原本PDF</h3>
                <p className="subtle">施設と週次の確認用です。</p>
              </div>
            </div>
            {pdfUrl ? (
              <iframe title="workflow-v2-original-pdf" src={pdfUrl} className="pdf-frame pdf-frame-wide" />
            ) : (
              <div className="pdf-placeholder">{pdfError || "PDFを読み込み中..."}</div>
            )}
          </div>
        </section>
        ) : null}

        {visibleStep === 1.5 ? (
        <section className="panel quad-review-panel">
          <p className="step-tag">Step1.5</p>
          <header className="panel-header">
            <div>
              <h2>4点推定の確認 / 手動補正</h2>
              <p className="subtle">
                OCRが失敗した場合や、OCR結果の行・列位置がずれている場合に使います。推定4点が表外枠に合っていればOK、合っていなければ手動で左上→右上→右下→左下の順に指定します。
              </p>
            </div>
            <Button className="btn ghost workflow-ordinary-control" type="button" onClick={() => void loadQuadReview()} disabled={quadReviewLoading || Boolean(busy)}>
              {quadReviewLoading ? "取得中..." : "4点推定を再取得"}
            </Button>
          </header>
          {quadReviewMessage ? <div className="notice error">{quadReviewMessage}</div> : null}
          {quadReview?.estimate ? <p role="status">{quadReview.estimate.status === "ok" ? "推定した四隅を原本と照合してください。" : "四隅の自動推定を確定できません。表外枠の四隅を指定してください。"}</p> : null}
          {quadReview?.estimate ? (
            <details><summary>四隅の自動推定の診断詳細</summary>
            <div className="quad-review-summary">
              <div>
                <span className="field-label">判定</span>
                <strong>{quadReview.estimate.status || "-"}</strong>
              </div>
              <div>
                <span className="field-label">NG理由</span>
                <p>{(quadReview.estimate.reasons || []).join(" / ") || "なし"}</p>
              </div>
              <div>
                <span className="field-label">警告</span>
                <p>{(quadReview.estimate.warnings || []).join(" / ") || "なし"}</p>
              </div>
              <div>
                <span className="field-label">許容範囲</span>
                <p>
                  平均offset OK上限 {quadReview.tolerance_policy?.mean_abs_offset_px_ok_max ?? 4.5}px /
                  NG {quadReview.tolerance_policy?.mean_abs_offset_px_hard_ng ?? 8}px /
                  hit率下限 {quadReview.tolerance_policy?.hit_rate_min ?? 0.78}
                </p>
              </div>
            </div></details>
          ) : null}
          <div className="quad-review-actions">
            <Button
              className="btn primary workflow-ordinary-control"
              type="button"
              onClick={() => void saveQuadAndRerun("approved_estimate", suggestedQuad)}
              disabled={Boolean(busy || suggestedQuad.length !== 4)}
            >
              推定4点をOKにしてOCR再実行
            </Button>
            <Button
              className="btn ghost workflow-ordinary-control"
              type="button"
              onClick={() => {
                beginWorkflowEditorEdit("quad");
                setManualQuadMode(true);
                setManualQuadPoints([]);
              }}
              disabled={Boolean(busy)}
            >
              NG: 手動で4点指定
            </Button>
            {manualQuadMode ? (
              <>
                <Button className="btn ghost workflow-ordinary-control" type="button" onClick={() => {
                  beginWorkflowEditorEdit("quad");
                  setManualQuadPoints([]);
                }} disabled={Boolean(busy)}>
                  手動点をクリア
                </Button>
                <Button
                  className="btn primary workflow-ordinary-control"
                  type="button"
                  onClick={() => void saveQuadAndRerun("manual_override", manualQuadPoints)}
                  disabled={Boolean(busy || manualQuadPoints.length !== 4)}
                >
                  手動4点を保存してOCR再実行
                </Button>
              </>
            ) : null}
          </div>
          {manualQuadMode ? (
            <div className="quad-order-guide">
              <div>
                <p className="workflow-warning">
                  手動指定中: {manualQuadPoints.length}/4 点。Q1左上 → Q2右上 → Q3右下 → Q4左下の時計回りで指定します。
                </p>
                <p className="subtle">表全体の外枠の角を指定してください。データ行の先頭線ではなく、日付・区分・献立などの見出しを含む外枠です。</p>
              </div>
              <svg className="quad-order-diagram" viewBox="0 0 220 150" role="img" aria-label="4点指定順序 Q1左上 Q2右上 Q3右下 Q4左下">
                <rect x="36" y="28" width="148" height="92" rx="4" className="quad-order-box" />
                <path d="M58 24 H162 M188 50 V100 M162 124 H58 M32 100 V50" className="quad-order-arrow" />
                <polygon points="162,18 182,24 162,30" className="quad-order-arrow-head" />
                <polygon points="194,100 188,120 182,100" className="quad-order-arrow-head" />
                <polygon points="58,130 38,124 58,118" className="quad-order-arrow-head" />
                <polygon points="26,50 32,30 38,50" className="quad-order-arrow-head" />
                <g className="quad-order-point">
                  <circle cx="36" cy="28" r="14" />
                  <text x="36" y="33">Q1</text>
                </g>
                <g className="quad-order-point">
                  <circle cx="184" cy="28" r="14" />
                  <text x="184" y="33">Q2</text>
                </g>
                <g className="quad-order-point">
                  <circle cx="184" cy="120" r="14" />
                  <text x="184" y="125">Q3</text>
                </g>
                <g className="quad-order-point">
                  <circle cx="36" cy="120" r="14" />
                  <text x="36" y="125">Q4</text>
                </g>
              </svg>
            </div>
          ) : null}
          <div className="quad-review-canvas-wrap">
            {quadImageSrc ? (
              <div className="quad-review-canvas">
                <img
                  src={quadImageSrc}
                  alt="4点推定確認"
                  onClick={handleQuadImageClick}
                  className={manualQuadMode ? "quad-clickable-image" : ""}
                />
                <svg viewBox={`0 0 ${quadImageWidth} ${quadImageHeight}`} aria-hidden="true">
                  {!manualQuadMode && suggestedQuad.length === 4 ? (
                    <polygon
                      points={suggestedQuad.map((point) => `${point[0]},${point[1]}`).join(" ")}
                      className="quad-estimate-polygon"
                    />
                  ) : null}
                  {quadPolylinePoints ? (
                    <polyline points={`${quadPolylinePoints} ${activeQuad.length === 4 ? `${activeQuad[0][0]},${activeQuad[0][1]}` : ""}`} className="quad-active-polyline" />
                  ) : null}
                  {(activeQuad || []).map((point, idx) => (
                    <g key={`quad-point-${idx}`}>
                      <circle cx={point[0]} cy={point[1]} r="18" className={manualQuadMode ? "quad-manual-point" : "quad-estimate-point"} />
                      <text x={point[0] + 24} y={point[1] - 18} className="quad-point-label">Q{idx + 1}</text>
                    </g>
                  ))}
                </svg>
              </div>
            ) : (
              <div className="pdf-placeholder">{quadReviewLoading ? "4点確認画像を取得中..." : "4点確認画像がありません。"}</div>
            )}
          </div>
        </section>
        ) : null}

        {visibleStep === 1.6 ? (
        <section className="panel header-axis-review-panel">
          <p className="step-tag">Step1.6</p>
          <header className="panel-header">
            <div>
              <h2>列の境界を確認</h2>
              <p className="subtle">
                {headerAxisReview?.guidance?.message || "列の位置を確認しています。"}
              </p>
            </div>
            <div className="row-actions">
              <label className="header-axis-timeout-control">
                <span>timeout</span>
                <Input inputProps={{ "min": String(MIN_HEADER_AXIS_REQUEST_TIMEOUT_MS / 1000), "max": String(MAX_HEADER_AXIS_REQUEST_TIMEOUT_MS / 1000), "step": "30", "aria-label": "ヘッダー補正API timeout 秒" }} disableUnderline className="workflow-ordinary-control"
                  type="number"
                  value={headerAxisTimeoutSeconds}
                  onChange={(event) => setHeaderAxisTimeoutSeconds(event.target.value)}
                />
                <span>秒</span>
              </label>
              <Button className="btn ghost workflow-ordinary-control" type="button" onClick={() => void loadHeaderAxisReview()} disabled={headerAxisLoading || Boolean(busy)}>
                {headerAxisLoading ? "取得中..." : "ヘッダーを再取得"}
              </Button>
              <Button
                className={(`btn ghost ${headerAxisAddMode ? "active" : ""}`) + " workflow-ordinary-control"}
                type="button"
                onClick={() => {
                  setHeaderAxisAddMode((current) => !current);
                  setHeaderAxisMessage("");
                }}
                disabled={headerAxisLoading || Boolean(busy) || !headerAxisImageSrc}
              >
                {headerAxisAddMode ? "追加位置をクリック" : "縦軸を追加"}
              </Button>
              <Button className="btn ghost workflow-ordinary-control" type="button" onClick={deleteSelectedHeaderAxis} disabled={headerAxisLoading || Boolean(busy) || selectedHeaderAxisIndex === null}>
                選択軸を削除
              </Button>
              <Button className="btn ghost workflow-ordinary-control" type="button" onClick={resetHeaderAxisXs} disabled={headerAxisLoading || Boolean(busy) || !headerAxisReview}>
                自動検出に戻す
              </Button>
              <Button className="btn primary workflow-ordinary-control" type="button" onClick={() => void saveHeaderAxisAndRerun()} disabled={Boolean(busy || !headerAxisImageSrc || headerAxisXs.length < 2 || (headerAxisExpectedCount > 0 && headerAxisXs.length !== headerAxisExpectedCount))}>
                ヘッダー補正を保存してOCR再実行
              </Button>
            </div>
          </header>
          {headerAxisCountWarning ? <div className="notice warning">{headerAxisCountWarning}</div> : null}
          <p className="subtle">
            現在 {headerAxisXs.length} 本{headerAxisExpectedCount ? ` / テンプレート期待 ${headerAxisExpectedCount} 本` : ""}。
            縦軸をクリックすると選択、ドラッグで移動、追加モード中は画像上のクリック位置に縦軸を追加します。
          </p>
          {headerAxisMessage ? <div className="notice error">{headerAxisMessage}</div> : null}
          {headerAxisReview?.error_detail ? <details><summary>列の自動推定の診断詳細</summary>{headerAxisReview.error_detail}</details> : null}
          {headerAxisReview?.prerequisite_action === "review_or_edit_quad" ? <Button onClick={() => setVisibleStep(1.5)}>先に表の四隅を指定</Button> : null}
          <label>確認する列境界 <select value={selectedHeaderAxisIndex ?? ""} onChange={event => setSelectedHeaderAxisIndex(event.target.value === "" ? null : Number(event.target.value))}>
            <option value="">選択してください</option>
            {headerAxisXs.map((_, index) => <option key={index} value={index}>{headerAxisXs.length !== headerAxisExpectedCount ? `境界候補${index + 1}（列の対応は未確定）` : index === 0 ? "表の左端" : index === headerAxisXs.length - 1 ? "表の右端" : `${headerAxisReview?.column_labels?.[index - 1] || `列${index}`} と ${headerAxisReview?.column_labels?.[index] || `列${index + 1}`} の間`}</option>)}
          </select></label>
          <div className="header-axis-canvas-wrap">
            {headerAxisImageSrc ? (
              <div className="header-axis-canvas">
                <img src={headerAxisImageSrc} alt="ヘッダー交点補正" />
                <svg
                  viewBox={`0 0 ${headerAxisImageWidth} ${headerAxisImageHeight}`}
                  onPointerMove={handleHeaderAxisPointerMove}
                  onPointerUp={() => setDraggingHeaderAxisIndex(null)}
                  onPointerCancel={() => setDraggingHeaderAxisIndex(null)}
                  onClick={handleHeaderAxisCanvasClick}
                  aria-label="ヘッダー交点補正"
                >
                  {headerAxisXs.map((x, idx) => {
                    const displayX = x - headerAxisCropX0;
                    const selected = selectedHeaderAxisIndex === idx;
                    return (
                      <g key={`header-axis-${idx}`}>
                        <line x1={displayX} y1={0} x2={displayX} y2={headerAxisImageHeight} className={`header-axis-line ${selected ? "selected" : ""}`} onPointerDown={event => {event.stopPropagation(); event.currentTarget.setPointerCapture(event.pointerId); setSelectedHeaderAxisIndex(idx); setDraggingHeaderAxisIndex(idx);}} />
                        {(selected ? headerAxisDisplayYLevels : headerAxisDisplayYLevels.slice(0, 1)).map((y, yIdx) => (
                          <circle
                            key={`header-axis-${idx}-${yIdx}`}
                            cx={displayX}
                            cy={y - headerAxisCropY0}
                            r="10"
                            className={`header-axis-point ${selected ? "selected" : ""}`}
                            onPointerDown={(event) => {
                              event.preventDefault();
                              event.stopPropagation();
                              event.currentTarget.setPointerCapture(event.pointerId);
                              setSelectedHeaderAxisIndex(idx);
                              setDraggingHeaderAxisIndex(idx);
                            }}
                            onClick={(event) => {
                              event.stopPropagation();
                              setSelectedHeaderAxisIndex(idx);
                              setHeaderAxisAddMode(false);
                            }}
                          />
                        ))}
                        <text
                          x={displayX + 8}
                          y={20}
                          className={`header-axis-label ${selected ? "selected" : ""}`}
                          onClick={(event) => {
                            event.stopPropagation();
                            setSelectedHeaderAxisIndex(idx);
                            setHeaderAxisAddMode(false);
                          }}
                        >
                          {idx + 1}
                        </text>
                      </g>
                    );
                  })}
                </svg>
              </div>
            ) : (
              <div className="pdf-placeholder">{headerAxisLoading ? "ヘッダー確認画像を取得中..." : "ヘッダー確認画像がありません。"}</div>
            )}
          </div>
          <p className="subtle">
            保存すると現在の注文だけにヘッダーX軸補正を記録し、その補正を使って箱館OCRを再実行します。
          </p>
        </section>
        ) : null}

        {visibleStep === 1.7 ? (
        <section className="panel row-axis-review-panel">
          <p className="step-tag">Step1.7</p>
          <header className="panel-header">
            <div>
              <h2>行と日付の境界を確認</h2>
              <p className="subtle">
                {rowAxisReview?.guidance?.message || "行の位置を確認しています。"}
              </p>
            </div>
            <div className="row-actions">
              <Button className="btn ghost workflow-ordinary-control" type="button" onClick={() => void loadRowAxisReview()} disabled={rowAxisLoading || Boolean(busy)}>
                {rowAxisLoading ? "取得中..." : "行推定を再取得"}
              </Button>
              <Button
                className={(`btn ghost ${rowAxisAddMode ? "active" : ""}`) + " workflow-ordinary-control"}
                type="button"
                onClick={() => {
                  setRowAxisAddMode((current) => !current);
                  setRowAxisMessage("");
                }}
                disabled={rowAxisLoading || Boolean(busy) || !rowAxisImageSrc}
              >
                {rowAxisAddMode ? "追加位置をクリック" : "行境界を追加"}
              </Button>
              <Button className="btn ghost workflow-ordinary-control" type="button" onClick={deleteSelectedRowAxis} disabled={rowAxisLoading || Boolean(busy) || selectedRowAxisIndex === null}>
                選択行を削除
              </Button>
              <Button className="btn ghost workflow-ordinary-control" type="button" onClick={resetRowAxisYs} disabled={rowAxisLoading || Boolean(busy) || !rowAxisReview}>
                自動検出に戻す
              </Button>
              <Button className="btn primary workflow-ordinary-control" type="button" onClick={() => void saveRowAxisAndRerun()} disabled={Boolean(busy || !rowAxisImageSrc || rowAxisYs.length < 2 || rowAxisReview?.prerequisite_action)}>
                行推定補正を保存してOCR再実行
              </Button>
            </div>
          </header>
          {rowAxisWarning ? <div className="notice warning">{rowAxisWarning}</div> : null}
          {rowAxisReview?.error_detail ? <details><summary>行の自動推定の診断詳細</summary>{rowAxisReview.error_detail}</details> : null}
          {rowAxisReview?.prerequisite_action ? <Button onClick={() => setVisibleStep(rowAxisReview.prerequisite_action === "review_or_edit_quad" ? 1.5 : 1.6)}>{rowAxisReview.prerequisite_action === "review_or_edit_quad" ? "先に表の四隅を指定" : "先に列の境界を確認"}</Button> : null}
          {rowAxisReview?.guidance?.expected_body_count != null ? <p>献立 {rowAxisReview.guidance.expected_body_count} 行 / 検出 {rowAxisReview.guidance.observed_body_count ?? "未確定"} 行</p> : null}
          {rowAxisReview?.guidance?.missing_boundaries?.length ? <p role="status">未確認の区切り：{rowAxisReview.guidance.missing_boundaries.map(index => index === rowAxisReview.guidance?.expected_body_count ? "表の最下端" : `本文${index + 1}行目の上端`).join("、")}</p> : null}
          {rowAxisReview?.guidance?.extra_boundaries?.length ? <p role="status">余分な区切り候補：{rowAxisReview.guidance.extra_boundaries.map(index => `本文${index + 1}行目の上端`).join("、")}</p> : null}
          <label>確認する横線 <select value={selectedRowAxisIndex ?? ""} onChange={event => setSelectedRowAxisIndex(event.target.value === "" ? null : Number(event.target.value))}>
            <option value="">選択してください</option>
            {rowAxisYs.map((_, index) => <option key={index} value={index}>{index < (rowAxisReview?.header_band_count ?? 0) ? `見出しの境界${index + 1}` : index === rowAxisYs.length - 1 ? "表の最下端" : `本文${index - (rowAxisReview?.header_band_count ?? 0) + 1}行目の上端`}</option>)}
          </select></label>
          <div className="row-actions">
            {rowAxisReview?.calendar_days?.map((day, index) => (
              <label key={day.date}>
                {day.date} 最初の行
                <select value={rowDayBoundaries[index] ?? ""}
                  disabled={Boolean(busy)} onChange={event => {
                    beginWorkflowEditorEdit("row", true);
                    setRowDayBoundaries(current => current.map((value, i) => i === index ? event.target.value : value));
                    setSelectedRowAxisIndex(event.target.value === "" ? null : Number(event.target.value) + (rowAxisReview?.header_band_count ?? 0));
                  }}>
                  <option value="">原本で確認</option>
                  {rowAxisYs.slice(rowAxisReview.header_band_count ?? 0, -1).map((_, boundary) => <option value={boundary} key={boundary}>本文{boundary + 1}行目</option>)}
                </select>
                <span role={day.expected_band_count != null && rowDayBoundaries[index] !== "" && rowDayBoundaries[index + 1] !== "" && Number(rowDayBoundaries[index + 1]) - Number(rowDayBoundaries[index]) !== day.expected_band_count ? "alert" : undefined}>献立 {day.expected_band_count ?? "対象外"}行 / 選択 {
                  rowDayBoundaries[index] !== "" && rowDayBoundaries[index + 1] !== ""
                    ? Number(rowDayBoundaries[index + 1]) - Number(rowDayBoundaries[index]) : "未指定"}行</span>
              </label>
            ))}
            <label>最終日の下端
              <select value={rowDayBoundaries.at(-1) ?? ""}
                disabled={Boolean(busy)} onChange={event => {
                  beginWorkflowEditorEdit("row", true);
                  setRowDayBoundaries(current => current.map((value, i) => i === current.length - 1 ? event.target.value : value));
                  setSelectedRowAxisIndex(event.target.value === "" ? null : Number(event.target.value) + (rowAxisReview?.header_band_count ?? 0));
                }}>
                <option value="">原本で確認</option>
                {rowAxisYs.slice((rowAxisReview?.header_band_count ?? 0) + 1).map((_, index) => <option value={index + 1} key={index}>本文{index + 1}行目の下端</option>)}
              </select>
            </label>
          </div>
          <p className="subtle">
            現在 {rowAxisYs.length} 本。横線をクリックすると選択、ドラッグで移動、追加モード中は画像上のクリック位置に行境界を追加します。
          </p>
          {rowAxisMessage ? <div className="notice error">{rowAxisMessage}</div> : null}
          <div className="row-axis-canvas-wrap">
            {rowAxisImageSrc ? (
              <div className="row-axis-canvas">
                <img src={rowAxisImageSrc} alt="行推定補正" />
                <svg
                  viewBox={`0 0 ${rowAxisImageWidth} ${rowAxisImageHeight}`}
                  onPointerMove={handleRowAxisPointerMove}
                  onPointerUp={() => setDraggingRowAxisIndex(null)}
                  onPointerCancel={() => setDraggingRowAxisIndex(null)}
                  onClick={handleRowAxisCanvasClick}
                  aria-label="行推定補正"
                >
                  {rowAxisYs.map((y, idx) => {
                    const selected = selectedRowAxisIndex === idx;
                    return (
                      <g key={`row-axis-${idx}`}>
                        <line x1={0} y1={y} x2={rowAxisImageWidth} y2={y} className={`row-axis-line ${selected ? "selected" : ""}`} onPointerDown={event => {event.stopPropagation(); event.currentTarget.setPointerCapture(event.pointerId); setSelectedRowAxisIndex(idx); setDraggingRowAxisIndex(idx);}} />
                        <circle
                          cx={28}
                          cy={y}
                          r="10"
                          className={`row-axis-point ${selected ? "selected" : ""}`}
                          onPointerDown={(event) => {
                            event.preventDefault();
                            event.stopPropagation();
                            event.currentTarget.setPointerCapture(event.pointerId);
                            setSelectedRowAxisIndex(idx);
                            setDraggingRowAxisIndex(idx);
                          }}
                          onClick={(event) => {
                            event.stopPropagation();
                            setSelectedRowAxisIndex(idx);
                            setRowAxisAddMode(false);
                          }}
                        />
                        {selected ? <text
                          x={42}
                          y={y - 8}
                          className={`row-axis-label ${selected ? "selected" : ""}`}
                          onClick={(event) => {
                            event.stopPropagation();
                            setSelectedRowAxisIndex(idx);
                            setRowAxisAddMode(false);
                          }}
                        >
                          {idx < (rowAxisReview?.header_band_count ?? 0) ? `見出し${idx + 1}` : idx === rowAxisYs.length - 1 ? "表の最下端" : `本文${idx - (rowAxisReview?.header_band_count ?? 0) + 1}行目の上端`}
                          {rowAxisReview?.calendar_days?.map((day, dayIndex) =>
                            rowDayBoundaries[dayIndex] !== "" && Number(rowDayBoundaries[dayIndex]) + (rowAxisReview.header_band_count ?? 0) === idx
                              ? ` ${day.date}` : "").join("")}
                        </text> : null}
                      </g>
                    );
                  })}
                </svg>
              </div>
            ) : (
              <div className="pdf-placeholder">{rowAxisLoading ? "行推定確認画像を取得中..." : "行推定確認画像がありません。"}</div>
            )}
          </div>
          <p className="subtle">
            保存すると現在の注文だけに行Y軸補正を記録し、その補正を使って箱館OCRを再実行します。
          </p>
        </section>
        ) : null}

        {visibleStep === 2 ? (
        <section className="panel">
          <p className="step-tag">Step2</p>
          <header className="panel-header">
            <div>
              <h2>正解 OCR を一つ選ぶ</h2>
              <p className="subtle">選択変更または削除時は、派生 sheet / bagging / output / confirmed snapshot を無効化します。</p>
            </div>
            <div className="row-actions">
              <Button className="btn ghost workflow-ordinary-control" type="button" onClick={() => setVisibleStep(1.5)} disabled={Boolean(busy || !canReviewQuad)}>
                4点推定
              </Button>
              <Button className="btn ghost workflow-ordinary-control" type="button" onClick={() => setVisibleStep(1.6)} disabled={Boolean(busy)}>
                ヘッダー推定
              </Button>
              <Button className="btn ghost workflow-ordinary-control" type="button" onClick={() => setVisibleStep(1.7)} disabled={Boolean(busy)}>
                行推定
              </Button>
            </div>
          </header>
          {displayLoading ? <p role="status">OCR候補を取得中...</p> : null}
          {ocrHistoryBeforeId ? <Button type="button" disabled={Boolean(busy) || displayLoading || ocrHistoryLoading}
            onClick={() => void loadOcrHistoryPage()}>{ocrHistoryLoading ? "取得中..." : "過去のOCR候補を表示"}</Button> : null}
          <div className="ocr-result-list">
            {ocrResults.length ? (
              ocrResults.map((item) => (
                <div key={item.ocr_result_id} className={`ocr-card ${item === selectedOcr ? "selected" : ""}`}>
                  <div className="ocr-card-body">
                    <div>
                      <strong>{item.ocr_result_id}</strong>
                      <p className="subtle">
                        {item.status || "unknown"} / {item.source || "-"} / {formatDateTime(item.created_at)}
                      </p>
                      <p className="digest">{item.artifact_digest || ""}</p>
                      {item.recognition_review && item.recognition_review.count > 0 ? (
                        <div className="notice warning" role="alert">
                          <strong>{item.recognition_acceptance ? "確認済み" : item.selectable ? "読取注記" : "要確認"}: {item.recognition_review.count}セル</strong>
                          <p>{item.recognition_acceptance ? "確認した値を採用済みです。読み取り原文と理由は履歴として保持しています。" : item.selectable ? "記号・空欄などの認識原文を保持しています。数量内容による採用制限はありません。" : "原本・セル位置・認識ジョブの整合性を確認してください。数量の書換えでは解除できません。"}</p>
                          {!item.recognition_acceptance ? <Button disabled={Boolean(busy)} onClick={() => item.selectable ? selectOcr(item.ocr_result_id) : loadRecognitionAcceptance(item.ocr_result_id)}>{item.selectable ? "原文のまま採用" : "読み取り結果を確認して採用"}</Button> : null}
                          <Button disabled={Boolean(busy)} onClick={() => openRecognitionResume(item.ocr_result_id)}>
                            セル画像を確認・訂正
                          </Button>
                          <Button disabled={Boolean(busy)} onClick={() => openRecognitionResume(item.ocr_result_id, "full_manual/v1")}>
                            すべてのセルを手入力
                          </Button>
                          <details>
                            <summary>対象セルと読み取り結果</summary>
                            <ul>
                              {item.recognition_review.cells.map(cell => (
                                <li key={cell.sheet_cell}>
                                  {cell.sheet_cell}: 「{cell.raw_text}」
                                  {`（${recognitionReviewReason(cell.reason)}）`}
                                  {item.recognition_acceptance ? ` → 採用値: ${item.recognition_acceptance.values[cell.sheet_cell] === "" ? "空欄" : item.recognition_acceptance.values[cell.sheet_cell]}` : null}
                                </li>
                              ))}
                            </ul>
                          </details>
                        </div>
                      ) : null}
                    </div>
                  {item.detail_state === "not_loaded" ? (
                    <div className="notice warning" role="status">
                      詳細未取得
                      <Button className="btn ghost workflow-ordinary-control" type="button" disabled={Boolean(busy)} onClick={() => {
                        void loadOcrResultDetail(item.ocr_result_id).catch((err) => setError(formatApiError(err, "OCR結果詳細の取得に失敗しました")));
                      }}>詳細を表示</Button>
                    </div>
                  ) : <div className="ocr-overlay-preview-card">
                      <div className="preview-header">
                        <div>
                          <span className="field-label">{ocrPreviewMode === "original" ? "原本PDF" : "OCR Overlay"}</span>
                          <p className="subtle">
                            {ocrPreviewMode === "original"
                              ? "この注文の原本FAX PDFです。"
                              : "このOCR結果に紐づくoverlay成果物です。"}
                          </p>
                        </div>
                        <div className="preview-header-actions">
                          <div className="preview-mode-toggle" aria-label="OCR preview display mode">
                            <Button
                              className={(ocrPreviewMode !== "original" ? "active" : "") + " workflow-ordinary-control"}
                              type="button"
                              onClick={() => setOcrPreviewMode("overlay")}
                            >
                              オーバーレイ
                            </Button>
                            <Button
                              className={(ocrPreviewMode === "original" ? "active" : "") + " workflow-ordinary-control"}
                              type="button"
                              onClick={() => setOcrPreviewMode("original")}
                            >
                              原本PDF
                            </Button>
                          </div>
                          {ocrPreviewMode !== "original" && item.overlay_url ? (
                            <a className="ghost-link" href={item.overlay_url} target="_blank" rel="noreferrer">
                              別タブで開く
                            </a>
                          ) : null}
                          {ocrPreviewMode === "original" && pdfUrl ? (
                            <a className="ghost-link" href={pdfUrl} target="_blank" rel="noreferrer">
                              別タブで開く
                            </a>
                          ) : null}
                        </div>
                      </div>
                      {ocrPreviewMode !== "original" && item.overlay_url ? (
                        <img className="ocr-overlay-preview-image" src={item.overlay_url} alt={`${item.ocr_result_id} overlay`} />
                      ) : ocrPreviewMode === "original" && pdfUrl ? (
                        <iframe title={`${item.ocr_result_id}-original-pdf`} src={pdfUrl} className="ocr-overlay-preview-pdf" />
                      ) : (
                        <div className="preview-placeholder">
                          {ocrPreviewMode === "overlay"
                            ? item.overlay_message || "overlay成果物がありません。"
                            : pdfError || "原本PDFを読み込み中..."}
                        </div>
                      )}
                    </div>
                  }</div>
                  <div className="row-actions">
                    <Button className="btn workflow-ordinary-control" type="button" onClick={() => item.selectable === true ? selectOcr(item.ocr_result_id) : loadRecognitionAcceptance(item.ocr_result_id)} disabled={Boolean(busy) || item.detail_state === "not_loaded" || (item.selectable !== true && !item.recognition_review?.count)}>
                      {item.selectable === true ? "正解にする" : item.recognition_review?.count ? "確認して正解にする" : "正解にする"}
                    </Button>
                    <Button className="btn danger workflow-ordinary-control" type="button" onClick={() => deleteOcr(item.ocr_result_id)} disabled={Boolean(busy) || item.detail_state === "not_loaded"}>
                      完全削除
                    </Button>
                  </div>
                </div>
              ))
            ) : (
              !displayLoading && displayReadyRef.current === "ocr" ? <p className="subtle">OCR result はまだありません。Step1 から OCR を実行してください。</p> : null
            )}
          </div>
        </section>
        ) : null}

        {visibleStep === 3 ? (
        <section className="panel step3-panel">
          {displayLoading ? <p role="status">編集シートを取得中...</p> : null}
          <fieldset disabled={displayLoading || displayReadyRef.current !== "sheet"} style={{border: 0, margin: 0, padding: 0, minWidth: 0}}>
          <p className="step-tag">Step3</p>
          <h2>選択 OCR からシート作成 / 編集 / 保存</h2>
          {quantityReview(sheetPayload).length ? <details className="quantity-original-review">
            <summary>未確定の数量 {pendingQuantities(sheetPayload).length}件 / OCR原文を確認</summary>
            <div className="table-wrap"><table>
              <thead><tr><th>行</th><th>日付・献立</th><th>列</th><th>認識原文（数量には不採用）</th><th>確認</th></tr></thead>
              <tbody>{quantityReview(sheetPayload).map(item => {
                const value = sheetPayload?.rows[item.row_index]?.[item.col_index] || '';
                return <tr key={`${item.row_index}:${item.col_index}`}>
                  <td>{item.row_index + 1}</td>
                  <td>{sheetPayload?.rows[item.row_index]?.slice(0,3).join(' / ')}</td>
                  <td>{sheetPayload?.header[item.col_index] || item.field}</td>
                  <td style={{whiteSpace:'normal',overflowWrap:'anywhere',maxWidth:300}}>{item.raw_text}</td>
                  <td>{value ? '入力済み' : item.confirmed_blank ? '空欄確認済み' : <>
                    <Button type="button" disabled={Boolean(busy)} onClick={() => focusSheetInput(item.row_index,item.col_index)}>数量を入力</Button>
                    <Button type="button" disabled={Boolean(busy)} onClick={() => confirmQuantityBlank(item.row_index,item.col_index)}>空欄として確認</Button>
                  </>}</td>
                </tr>;
              })}</tbody>
            </table></div>
          </details> : null}
          {!workflow?.selected_ocr_result_id ? (
            <div className="notice warning">
              正解OCRが未選択です。Step2でOCR結果を一つ選択するまで、シート生成・保存はできません。
            </div>
          ) : null}
          <div className="row-actions step3-top-actions">
            <div className="step3-top-actions-left">
              <Button
                className="btn workflow-ordinary-control"
                type="button"
                onClick={generateSheetFromSelectedOcr}
                disabled={Boolean(busy || !workflow?.selected_ocr_result_id)}
              >
                {busy === "Step3 sheet source" ? "原本を検証してシート生成中..." : "選択OCRからシート生成"}
              </Button>
              <Button className="btn ghost workflow-ordinary-control" type="button" onClick={proposeSheetAutoEdit} disabled={Boolean(busy || !sheetPayload)}>
                AI自動補正を提案
              </Button>
              <Button className="btn ghost workflow-ordinary-control" type="button" onClick={applySheetAutoEditPatches} disabled={!autoEditPatches.length || Boolean(busy)}>
                AI提案を反映
              </Button>
              <Button className="btn ghost workflow-ordinary-control" type="button" onClick={runAnomalyReview} disabled={Boolean(busy || !sheetPayload)}>
                異常チェック
              </Button>
              <Button className="btn ghost workflow-ordinary-control" type="button" onClick={() => setVisibleStep(1.5)} disabled={Boolean(busy || !canReviewQuad)}>
                4点からOCR再実行
              </Button>
              <Button className="btn ghost workflow-ordinary-control" type="button" onClick={applyAnomalyCorrections} disabled={!anomalyWarnings.some((warning) => String(warning.suggested_value || "").trim()) || Boolean(busy)}>
                異常を補正
              </Button>
              <Button className="btn ghost workflow-ordinary-control" type="button" onClick={showSheetReview} disabled={Boolean(!sheetPayload || !step3PreviewImageUrl)}>
                {effectiveSheetReviewConfirmed ? "シート確認済み" : "シート確認"}
              </Button>
              <Button
                className="btn primary workflow-ordinary-control"
                type="button"
                onClick={saveSheet}
                disabled={Boolean(busy || !canSaveSheet)}
                title={!effectiveAnomalyReviewConfirmed || !effectiveSheetReviewConfirmed ? "保存前に異常チェックとシート確認を完了してください。" : undefined}
              >
                {busy === "Step3 sheet save" ? "保存中..." : "シートを保存"}
              </Button>
              <span className={["pre-save-checks", effectiveAnomalyReviewConfirmed && effectiveSheetReviewConfirmed ? "ready" : ""].filter(Boolean).join(" ")}>
                異常チェック: {effectiveAnomalyReviewConfirmed ? "済" : "未"} / シート確認: {effectiveSheetReviewConfirmed ? "済" : "未"}
              </span>
            </div>
            <div className="step3-top-actions-right">
              <Button
                className="btn ghost workflow-ordinary-control"
                type="button"
                onClick={() => setStep3LayoutMode((current) => (current === "side-by-side" ? "stacked" : "side-by-side"))}
              >
                {step3LayoutMode === "side-by-side" ? "上下表示に切替" : "左右表示に切替"}
              </Button>
              <label className="toolbar-field expanded-cell-toggle">
                <span>拡大セルコピー</span>
                <NativeSelect disableUnderline className="workflow-ordinary-control"
                  value={expandedCellCopyMode}
                  onChange={(event) => void updateExpandedCellCopyMode(event.target.value as ExpandedCellCopyMode)}
                  disabled={Boolean(busy || expandedCellCopySaving)}
                >
                  <option value="auto">自動</option>
                  <option value="enabled">ON</option>
                  <option value="disabled">OFF</option>
                </NativeSelect>
              </label>
            </div>
          </div>
          <p className="subtle">
            拡大セルコピーは、merged cell施設で同じ食区分内へ数量を反映する設定です。変更後は選択OCRからシートを再生成してください。
          </p>
          {sheetPayload ? (
            <div className={`step3-workspace ${step3LayoutMode}`}>
              <div className="step3-overlay-pane">
                <div className="preview-header">
                  <div>
                    <span className="field-label">
                      {ocrPreviewMode === "sheet" ? "シート確認" : ocrPreviewMode === "overlay" ? "OCR Overlay" : "原本PDF"}
                    </span>
                    <p className="subtle">
                      {ocrPreviewMode === "sheet"
                        ? "現在のシート値を対象セル右上に重ねて確認します。"
                        : ocrPreviewMode === "overlay"
                          ? "現在セルに対応する行・列をoverlay上に表示します。"
                          : "原本FAX PDFを確認します。カーソル表示はoverlay/シート確認時だけ有効です。"}
                    </p>
                  </div>
                  <div className="preview-header-actions">
                    <div className="preview-mode-toggle" aria-label="Step3 preview display mode">
                      <Button
                        className={(ocrPreviewMode === "overlay" ? "active" : "") + " workflow-ordinary-control"}
                        type="button"
                        aria-pressed={ocrPreviewMode === "overlay"}
                        onClick={() => setOcrPreviewMode("overlay")}
                      >
                        オーバーレイ
                      </Button>
                      <Button
                        className={(ocrPreviewMode === "original" ? "active" : "") + " workflow-ordinary-control"}
                        type="button"
                        aria-pressed={ocrPreviewMode === "original"}
                        onClick={() => setOcrPreviewMode("original")}
                      >
                        原本PDF
                      </Button>
                      <Button
                        className={(ocrPreviewMode === "sheet" ? "active" : "") + " workflow-ordinary-control"}
                        type="button"
                        aria-pressed={ocrPreviewMode === "sheet"}
                        onClick={() => setOcrPreviewMode("sheet")}
                      >
                        シート確認
                      </Button>
                    </div>
                    {ocrPreviewMode !== "original" && step3PreviewImageUrl ? (
                      <a className="ghost-link" href={step3PreviewImageUrl} target="_blank" rel="noreferrer">
                        別タブで開く
                      </a>
                    ) : null}
                    {step3PreviewPdfUrl ? (
                      <a className="ghost-link" href={step3PreviewPdfUrl} target="_blank" rel="noreferrer">
                        別タブで開く
                      </a>
                    ) : null}
                  </div>
                </div>
                <div className="step3-overlay-canvas">
                  {step3PreviewPdfUrl ? (
                    <iframe title="workflow-v2-step3-original-pdf" src={step3PreviewPdfUrl} className="step3-overlay-pdf" />
                  ) : ocrPreviewMode !== "original" && step3PreviewImageUrl ? (
                    <>
                      <img
                        ref={overlayImageRef}
                        className="step3-overlay-image"
                        src={step3PreviewImageUrl}
                        alt={`${selectedOcr?.ocr_result_id || "selected"} ${ocrPreviewMode}`}
                        onLoad={(event) => {
                          const image = event.currentTarget;
                          setOverlayImageSize({
                            naturalWidth: image.naturalWidth,
                            naturalHeight: image.naturalHeight,
                            width: image.clientWidth,
                            height: image.clientHeight,
                          });
                        }}
                      />
                      {focusedSheetCell && (focusedRowBox || focusedColumnBox || focusedTargetBox) ? (
                        <>
                          {focusedRowBox ? (
                            <span
                              className="overlay-row-highlight"
                              style={{
                                left: `${focusedRowBox.left}px`,
                                top: `${focusedRowBox.top}px`,
                                width: `${focusedRowBox.width}px`,
                                height: `${focusedRowBox.height}px`,
                              }}
                            />
                          ) : null}
                          {focusedColumnBox ? (
                            <span
                              className="overlay-col-highlight"
                              style={{
                                left: `${focusedColumnBox.left}px`,
                                top: `${focusedColumnBox.top}px`,
                                width: `${focusedColumnBox.width}px`,
                                height: `${focusedColumnBox.height}px`,
                              }}
                            />
                          ) : null}
                          {focusedTargetBox ? (
                            <span
                              className="overlay-cell-highlight"
                              style={{
                                left: `${focusedTargetBox.left}px`,
                                top: `${focusedTargetBox.top}px`,
                                width: `${focusedTargetBox.width}px`,
                                height: `${focusedTargetBox.height}px`,
                              }}
                            />
                          ) : null}
                        </>
                      ) : null}
                      {focusedSheetCell ? (
                        <span className={`overlay-cursor-caption ${focusedTargetBox ? "ready" : "missing"}`}>
                          現在セル: R{focusedSheetCell.rowIndex + 1} C{focusedSheetCell.colIndex + 1}
                          {focusedTargetBox ? " / overlay対応あり" : " / overlay対応なし"}
                        </span>
                      ) : null}
                      {canRenderSheetReviewValues ? (
                        <div className="sheet-review-overlay" aria-label="sheet values overlay">
                          {sheetReviewItems.map((entry) => (
                            <span
                              key={`sheet-review-${entry.rowIndex}-${entry.colIndex}`}
                              className="sheet-review-value"
                              style={{
                                left: `${entry.box.left + entry.box.width + 6}px`,
                                top: `${entry.box.top + 3}px`,
                              }}
                              title={`R${entry.rowIndex + 1} C${entry.colIndex + 1}: ${entry.value}`}
                            >
                              {entry.value}
                            </span>
                          ))}
                        </div>
                      ) : null}
                    </>
                  ) : (
                    <div className="preview-placeholder">
                      {ocrPreviewMode === "overlay"
                        ? selectedOcr?.overlay_message || "overlay成果物がありません。"
                        : ocrPreviewMode === "sheet"
                          ? pdfError || selectedOcr?.overlay_message || "シート確認に使える画像がありません。"
                        : pdfError || "原本PDFを読み込み中..."}
                    </div>
                  )}
                </div>
              </div>
              <div className="step3-sheet-pane">
                <div className="sheet-toolbar">
                  <div className="toolbar-row">
                    <Button className="btn ghost workflow-ordinary-control" type="button" onClick={applyVisibleOcrSuggestions} disabled={!ocrOverlayItemMap.size || Boolean(busy)}>
                      表示中提案を採用
                    </Button>
                    <label className="toolbar-field">
                      <span>OCR信頼度表示</span>
                      <NativeSelect disableUnderline className="workflow-ordinary-control" value={ocrConfidenceDisplayMode} onChange={(event) => setOcrConfidenceDisplayMode(event.target.value as ConfidenceDisplayMode)}>
                        <option value="strict">厳格表示</option>
                        <option value="assisted">補助表示</option>
                        <option value="suggestion">提案表示</option>
                      </NativeSelect>
                    </label>
                  </div>
                  <div className="toolbar-row">
                    <label className="toolbar-field">
                      <span>入替元数量列</span>
                      <NativeSelect disableUnderline className="workflow-ordinary-control" value={swapLeftColumn} onChange={(event) => setSwapLeftColumn(event.target.value)}>
                        <option value="">数量列</option>
                        {quantityColumnOptions.map((option) => (
                          <option key={`swap-left-${option.idx}`} value={option.idx}>{option.label}</option>
                        ))}
                      </NativeSelect>
                    </label>
                    <label className="toolbar-field">
                      <span>入替先数量列</span>
                      <NativeSelect disableUnderline className="workflow-ordinary-control" value={swapRightColumn} onChange={(event) => setSwapRightColumn(event.target.value)}>
                        <option value="">数量列</option>
                        {quantityColumnOptions.map((option) => (
                          <option key={`swap-right-${option.idx}`} value={option.idx}>{option.label}</option>
                        ))}
                      </NativeSelect>
                    </label>
                    <Button className="btn ghost workflow-ordinary-control" type="button" onClick={swapQuantityColumns} disabled={!swapLeftColumn || !swapRightColumn || Boolean(busy)}>
                      数量列を入替
                    </Button>
                    <label className="toolbar-field">
                      <span>数量列一括入力</span>
                      <NativeSelect disableUnderline className="workflow-ordinary-control" value={columnFillTarget} onChange={(event) => setColumnFillTarget(event.target.value)}>
                        <option value="">数量列</option>
                        {quantityColumnOptions.map((option) => (
                          <option key={`fill-${option.idx}`} value={option.idx}>{option.label}</option>
                        ))}
                      </NativeSelect>
                    </label>
                    <Input disableUnderline className="compact-input workflow-ordinary-control" value={columnFillValue} onChange={(event) => setColumnFillValue(event.target.value)} placeholder="数字" />
                    <Button className="btn ghost workflow-ordinary-control" type="button" onClick={fillQuantityColumn} disabled={!columnFillTarget || !columnFillValue.trim() || Boolean(busy)}>
                      列全体へ入力
                    </Button>
                  </div>
                  <p className="subtle">
                    raw {Number(sheetPayload.ocr_numeric_cell_summary?.raw_ocr_numeric_count || 0)} / accepted {Number(sheetPayload.ocr_numeric_cell_summary?.accepted_count || 0)} / deterministic {Number(sheetPayload.ocr_numeric_cell_summary?.deterministic_candidate_count || 0)} / weak {Number(sheetPayload.ocr_numeric_cell_summary?.weak_candidate_count || 0)}
                  </p>
                  {sheetAutoEditResult ? (
                    <div className="llm-review-panel">
                      <div className="llm-review-header">
                        <strong>AI自動編集候補</strong>
                        <span>{sheetAutoEditResult.patches?.length || 0}件 / AI: {formatAiStatus(sheetAutoEditResult.llm?.status || sheetAutoEditResult.job?.status)}</span>
                      </div>
                      <p className="subtle">
                        原本FAX画像と現在のシートだけを照合し、100%一致と断定できない数量セルに候補を提案します。
                        {sheetAutoEditResult.llm?.fax_image && typeof sheetAutoEditResult.llm.fax_image === "object"
                          ? ` FAX画像: ${formatAiStatus((sheetAutoEditResult.llm.fax_image as Record<string, unknown>).status)}`
                          : ""}
                      </p>
                      {sheetAutoEditResult.patches?.length ? (
                        <div className="table-wrap anomaly-table-wrap step3-anomaly-table-wrap">
                          <table className="anomaly-table auto-edit-table">
                            <thead>
                              <tr>
                                <th>操作</th>
                                <th>行</th>
                                <th>列</th>
                                <th>現状</th>
                                <th>候補</th>
                                <th>理由</th>
                              </tr>
                            </thead>
                            <tbody>
                              {sheetAutoEditResult.patches.slice(0, 40).map((patch, idx) => (
                                <tr
                                  key={`auto-edit-${idx}`}
                                  className={[
                                    "auto-edit-candidate-row",
                                    selectedAutoEditIndex === idx ? "selected-auto-edit-row" : "",
                                  ].filter(Boolean).join(" ")}
                                  onClick={() => selectAutoEditPatch(patch, idx)}
                                >
                                  <td className="anomaly-row-actions-cell">
                                    <div className="inline-row-actions">
                                      <Button
                                        className="btn tiny row-apply-button workflow-ordinary-control"
                                        type="button"
                                        disabled={!String(patch.suggested_value || "").trim()}
                                        onClick={(event) => {
                                          event.stopPropagation();
                                          applySingleSheetAutoEditPatch(patch);
                                        }}
                                      >
                                        採用
                                      </Button>
                                      <Button
                                        className="btn tiny ghost workflow-ordinary-control"
                                        type="button"
                                        onClick={(event) => {
                                          event.stopPropagation();
                                          dismissSingleSheetAutoEditPatch(patch);
                                        }}
                                      >
                                        却下
                                      </Button>
                                    </div>
                                  </td>
                                  <td>R{patch.row_index + 1}</td>
                                  <td>{patch.label || patch.field || `C${patch.col_index + 1}`}</td>
                                  <td>{patch.current_value || "空"}</td>
                                  <td><strong>{patch.suggested_value}</strong></td>
                                  <td>{patch.reason || patch.evidence || ""}</td>
                                </tr>
                              ))}
                            </tbody>
                          </table>
                        </div>
                      ) : sheetAutoEditResult.llm?.status === "failed" || sheetAutoEditResult.llm?.status === "partial_failed" ? (
                        <p className="subtle error">
                          AI自動編集の解析に失敗しました。
                          {typeof sheetAutoEditResult.llm?.error === "string" && sheetAutoEditResult.llm.error
                            ? ` ${sheetAutoEditResult.llm.error}`
                            : " 候補なしとは判定していません。"}
                        </p>
                      ) : sheetAutoEditResult.job?.status === "running" || sheetAutoEditResult.llm?.status === "running" ? (
                        <p className="subtle">AI自動編集を実行中です。完了したら候補を表示します。</p>
                      ) : (
                        <p className="subtle">修正候補はありません。</p>
                      )}
                    </div>
                  ) : null}
                  {anomalyReview ? (
                    <div className={["anomaly-review-panel", anomalyWarnings.length ? "" : "ok"].filter(Boolean).join(" ")}>
                      <div className="llm-review-header">
                        <strong>数量異常チェック</strong>
                        <span>{anomalyWarnings.length}件 / AI: {formatAiStatus(anomalyReview?.llm && typeof anomalyReview.llm === "object" ? (anomalyReview.llm as Record<string, unknown>).status : null)}</span>
                      </div>
                      <p className="subtle">
                        保存前のシート内数値だけを使って異常候補を出します。行を選ぶと、右のシートと左のOCR overlayで該当セルを表示します。
                      </p>
                      {anomalyWarnings.length ? (
                        <div className="table-wrap anomaly-table-wrap step3-anomaly-table-wrap">
                          <table className="anomaly-table">
                            <thead>
                              <tr>
                                <th>操作</th>
                                <th>重要度</th>
                                <th>日付</th>
                                <th>食区分</th>
                                <th>メニュー</th>
                                <th>行</th>
                                <th>列</th>
                                <th>値</th>
                                <th>補正案</th>
                                <th>基準</th>
                                <th>内容</th>
                              </tr>
                            </thead>
                            <tbody>
                              {anomalyWarnings.slice(0, 80).map((warning, idx) => (
                                <tr
                                  key={`step3-anomaly-${idx}`}
                                  className={[
                                    `anomaly-${warning.severity || "medium"}`,
                                    selectedAnomalyIndex === idx ? "selected-anomaly-row" : "",
                                  ].filter(Boolean).join(" ")}
                                  onClick={() => selectAnomalyWarning(warning, idx)}
                                >
                                  <td className="anomaly-row-actions-cell">
                                    <div className="inline-row-actions">
                                      <Button
                                        className="btn tiny row-apply-button workflow-ordinary-control"
                                        type="button"
                                        disabled={!String(warning.suggested_value || "").trim()}
                                        onClick={(event) => {
                                          event.stopPropagation();
                                          applySingleAnomalyCorrection(warning);
                                        }}
                                      >
                                        反映
                                      </Button>
                                      <Button
                                        className="btn tiny ghost workflow-ordinary-control"
                                        type="button"
                                        onClick={(event) => {
                                          event.stopPropagation();
                                          dismissSingleAnomalyWarning(warning);
                                        }}
                                      >
                                        却下
                                      </Button>
                                    </div>
                                  </td>
                                  <td>{formatAnomalySeverity(warning.severity)}</td>
                                  <td>{anomalyContextValue(warning, "date") || "-"}</td>
                                  <td>{anomalyContextValue(warning, "daypart") || "-"}</td>
                                  <td className="anomaly-menu-cell">{anomalyContextValue(warning, "menu") || "-"}</td>
                                  <td>{typeof warning.row_index === "number" ? warning.row_index + 1 : "-"}</td>
                                  <td>{warning.label || warning.field || (typeof warning.col_index === "number" ? `C${warning.col_index + 1}` : "-")}</td>
                                  <td>{warning.value || "-"}</td>
                                  <td>{warning.suggested_value || "-"}</td>
                                  <td>{formatAnomalyBasis(warning)}</td>
                                  <td>{warning.message || warning.type || "確認対象"}</td>
                                </tr>
                              ))}
                            </tbody>
                          </table>
                        </div>
                      ) : (
                        <p className="subtle">保存前シートで明確な異常候補はありません。</p>
                      )}
                    </div>
                  ) : null}
                </div>
                <div className="sheet-table-wrap">
                  <table className="sheet-table compact-sheet-table">
                    <thead>
                      <tr>
                        <th className="sheet-row-index-col">#</th>
                        {sheetPayload.header.map((label, colIdx) => (
                          <th
                            key={`${sheetPayload.fields[colIdx] || "col"}-${colIdx}`}
                            className={[
                              sheetWidthClass(sheetPayload.fields[colIdx]),
                              isLockedSheetField(sheetPayload.fields[colIdx]) ? "sticky-structural-col" : "",
                            ].filter(Boolean).join(" ")}
                            style={isLockedSheetField(sheetPayload.fields[colIdx]) ? { left: `${stickyLeftForSheetField(sheetPayload.fields[colIdx], colIdx)}px` } : undefined}
                          >
                            {label || sheetPayload.fields[colIdx]}
                          </th>
                        ))}
                      </tr>
                    </thead>
                    <tbody>
                      {sheetPayload.rows.map((row, rowIdx) => (
                        <tr className={sheetRowClassName(sheetPayload, rowIdx)} key={sheetPayload.row_ids?.[rowIdx] || `row-${rowIdx}`}>
                          <th className="sheet-row-index-col">{rowIdx + 1}</th>
                          {sheetPayload.fields.map((field, colIdx) => {
                            const confidenceTier = String(sheetPayload.cell_confidence_rows?.[rowIdx]?.[colIdx] || "").trim();
                            const belowThreshold = confidenceTier && !confidenceTierVisible(confidenceTier, ocrConfidenceDisplayMode);
                            const overlayItem = !String(row[colIdx] || "").trim() ? ocrOverlayItemMap.get(`${rowIdx}:${colIdx}`) : null;
                            const rawOverlayValue = String(overlayItem?.value || "").trim();
                            const overlayValue = isQuantityField(field) && !isNumericQuantity(rawOverlayValue) ? '' : rawOverlayValue;
                            const autoEditCell = autoEditCellMap.get(`${rowIdx}:${colIdx}`);
                            const autoEditSelected = autoEditCell && selectedAutoEditIndex === autoEditCell.index;
                            const autoEditCurrent = autoEditCell ? String(autoEditCell.patch.current_value ?? row[colIdx] ?? "").trim() : "";
                            const autoEditSuggested = autoEditCell ? String(autoEditCell.patch.suggested_value || "").trim() : "";
                            const anomalyCell = anomalyCellMap.get(`${rowIdx}:${colIdx}`);
                            const anomalySeverity = anomalyCell ? String(anomalyCell.warning.severity || "medium").trim() || "medium" : "";
                            const anomalySelected = anomalyCell && selectedAnomalyIndex === anomalyCell.index;
                            const anomalyCurrent = anomalyCell ? String(anomalyCell.warning.value ?? row[colIdx] ?? "").trim() : "";
                            const anomalySuggested = anomalyCell ? String(anomalyCell.warning.suggested_value || "").trim() : "";
                            return (
                              <td
                                key={`${field}-${colIdx}`}
                                className={[
                                  isLockedSheetField(field) ? "sticky-structural-col" : "",
                                  sheetWidthClass(field),
                                  confidenceTier ? `confidence-${confidenceTier}` : "",
                                  belowThreshold ? "below-confidence-threshold" : "",
                                  overlayValue ? "has-overlay-suggestion" : "",
                                  autoEditCell ? "sheet-auto-edit-candidate" : "",
                                  autoEditSelected ? "sheet-auto-edit-selected" : "",
                                  anomalySeverity ? `sheet-anomaly-${anomalySeverity}` : "",
                                  anomalySelected ? "sheet-anomaly-selected" : "",
                                ].filter(Boolean).join(" ")}
                                style={isLockedSheetField(field) ? { left: `${stickyLeftForSheetField(field, colIdx)}px` } : undefined}
                              >
                                <div className="sheet-input-wrap">
                                  {overlayValue ? <span className="sheet-overlay-suggestion">{overlayValue}</span> : null}
                                  {autoEditSuggested ? (
                                    <span className="sheet-cell-candidate sheet-cell-candidate-ai">
                                      {(autoEditCurrent || "空")}→{autoEditSuggested}
                                    </span>
                                  ) : null}
                                  {anomalySuggested ? (
                                    <span className="sheet-cell-candidate sheet-cell-candidate-anomaly">
                                      {(anomalyCurrent || "空")}→{anomalySuggested}
                                    </span>
                                  ) : null}
                                  <input
                                    key={`${sheetPayload.row_ids?.[rowIdx] || rowIdx}:${field}:${colIdx}:${row[colIdx] || ""}`}
                                    data-sheet-row={rowIdx}
                                    data-sheet-col={colIdx}
                                    defaultValue={pendingSheetCellEditsRef.current.get(`${rowIdx}:${colIdx}`)?.value ?? row[colIdx] ?? ""}
                                    readOnly={isLockedSheetField(field)}
                                    inputMode={isQuantityField(field) ? "decimal" : undefined}
                                    aria-label={pendingQuantityKeys.has(`${rowIdx}:${colIdx}`)
                                      ? `${rowIdx + 1}行目 ${sheetPayload.header[colIdx] || field}の要確認数量` : undefined}
                                    onFocus={() => setFocusedSheetCell({ rowIndex: rowIdx, colIndex: colIdx })}
                                    onBlur={() => {
                                      flushPendingSheetCellEdits();
                                    }}
                                    onKeyDown={(event) => handleSheetInputKeyDown(event, rowIdx, colIdx)}
                                    onChange={(event) => {
                                      const value = event.target.value;
                                      if (isQuantityField(field) && !/^-?[0-9０-９,]*(?:[.．][0-9０-９]*)?$/.test(value)) {
                                        event.target.value = pendingSheetCellEditsRef.current.get(`${rowIdx}:${colIdx}`)?.value ?? row[colIdx] ?? '';
                                        return;
                                      }
                                      updateSheetCell(rowIdx, colIdx, value);
                                    }}
                                  />
                                </div>
                                {pendingQuantityKeys.has(`${rowIdx}:${colIdx}`) ? (
                                  <div className="sheet-quantity-actions">
                                    <span>要確認</span>
                                    <button type="button" onClick={() => {
                                      setFocusedSheetCell({rowIndex: rowIdx, colIndex: colIdx});
                                      setOcrPreviewMode("original");
                                    }}>原本を見る</button>
                                    <button type="button" disabled={Boolean(busy)} onClick={() => confirmQuantityBlank(rowIdx, colIdx)}>空欄として確定</button>
                                  </div>
                                ) : null}
                              </td>
                            );
                          })}
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              </div>
            </div>
          ) : (
            <p className="subtle">Step2で正解OCRを選択してから、選択OCRだけを使ってシートを生成してください。</p>
          )}
          <details
            className="json-details"
            onToggle={(event) => {
              if (event.currentTarget.open && sheetJsonStale) {
                refreshSheetJsonForDetails();
              }
            }}
          >
            <summary>保存予定JSONを確認</summary>
            <Input inputProps={{ "spellCheck": false }} disableUnderline multiline className="workflow-ordinary-control"
              value={sheetJson}
              onChange={(event) => {
                const nextJson = event.target.value;
                setSheetJson(nextJson);
                markSheetDirty();
                setSheetJsonStale(false);
                pendingSheetCellEditsRef.current.clear();
                try {
                  const parsed = normalizeSheetPayload(JSON.parse(nextJson));
                  setSheetPayload(parsed);
                } catch {
                  setSheetPayload(null);
                }
              }}
            />
          </details>
          </fieldset>
        </section>
        ) : null}

        {visibleStep === 4 ? (
        <section className="panel">
          <p className="step-tag">Step4</p>
          <header className="panel-header">
            <div>
              <h2>出力確認</h2>
              <p className="subtle">袋分け、ラベル、納品書、総量をまとめて確認して、問題なければ注文を確定します。</p>
            </div>
            <div className="row-actions">
              <Button className="btn primary workflow-ordinary-control" type="button" onClick={runBagging} disabled={Boolean(busy || displayLoading || displayReadyRef.current !== "output" || menuAmountUnresolved || pendingQuantityKeys.size || !workflow?.saved_sheet_id)}>
                出力確認を作成
              </Button>
              <Button className="btn primary workflow-ordinary-control" type="button" onClick={finalConfirm} disabled={Boolean(busy || displayLoading || displayReadyRef.current !== "output" || (workflow?.state !== "confirmed" && (menuAmountUnresolved || pendingQuantityKeys.size || !workflow?.output_bundle_id)))}>
                {workflow?.state === "confirmed" ? "一覧にもどる" : "確定して一覧にもどる"}
              </Button>
            </div>
          </header>
          {pendingQuantityKeys.size || quantityOutputBlocked ? <div role="status" className="notice warning">
            {pendingQuantityKeys.size ? `未確定の数量 ${pendingQuantityKeys.size}件` : "保存済みシートに要確認の数量があります。"}
            <Button type="button" onClick={jumpToQuantityReview}>最初の要確認セルへ</Button>
          </div> : null}
          {displayLoading ? <p role="status">保存出力を取得中...</p> : null}
          {inspection?.bagging_result ? (
            <div className="result-summary">
              <h3>袋分け結果</h3>
              <div className="summary-grid summary-grid--compact">
                <div className="summary-primary-card">
                  <span className="field-label">対象行</span>
                  <p className="summary-value">{Number((inspection.bagging_result.summary as any)?.line_count || 0)}件</p>
                </div>
                <div className="summary-primary-card">
                  <span className="field-label">数量行</span>
                  <p className="summary-value">{Number((inspection.bagging_result.summary as any)?.quantity_line_count || 0)}件</p>
                </div>
                <div className="summary-primary-card">
                  <span className="field-label">合計数量</span>
                  <p className="summary-value">{formatWorkflowQuantity((inspection.bagging_result.summary as any)?.total_quantity)}</p>
                </div>
                <div className="summary-primary-card">
                  <span className="field-label">袋数</span>
                  <p className="summary-value">{bagRows.length}袋</p>
                </div>
              </div>
              {bagSummaryGroups.length ? (
                <div className="wrap-grid workflow-bag-groups">
                  <p className="bag-summary-note subtle">
                    同じ日付の数量セルをまとめて表示します。区分・メニュー・食種・エリアを確認してから確定してください。
                  </p>
                  {bagSummaryGroups.map((group) => (
                    <div key={`workflow-bag-${group.date}`} className="date-group">
                      <div className="date-group-header">
                        <span className="date-group-title">{group.date}</span>
                        <span className="group-count">{group.rows.length}件</span>
                      </div>
                      <div className="table-wrap">
                        <table className="bag-summary-table">
                          <thead>
                            <tr>
                              <th>食区</th>
                              <th>メニュー</th>
                              <th>区分</th>
                              <th>エリア</th>
                              <th>袋種</th>
                              <th>注文数</th>
                              <th>計算結果</th>
                            </tr>
                          </thead>
                          <tbody>
                            {group.rows.map((bag) => (
                              <tr key={`${group.date}-${bag.id}`}>
                                <td>{bag.daypart || "-"}</td>
                                <td>{bag.menu_name || "-"}</td>
                                <td>{normalizeDietLabel(bag.diet_type)}</td>
                                <td>{bag.area_id || "-"}</td>
                                <td>{formatWorkflowBagType(bag.bag_type)}</td>
                                <td className="bag-total-qty">{formatWorkflowQuantity(bag.total_quantity)}</td>
                                <td className="bag-calc-result-cell">
                                  <span className={`bag-count-badge${bag.bag_count > 1 ? " split" : ""}`}>
                                    {bag.bag_count}袋
                                  </span>
                                  {bag.bag_count > 1 ? (
                                    <span className="bag-calc-breakdown">{bag.breakdowns.join(" + ")}</span>
                                  ) : null}
                                </td>
                              </tr>
                            ))}
                          </tbody>
                        </table>
                      </div>
                    </div>
                  ))}
                </div>
              ) : (
                <p className="subtle">数量行がありません。</p>
              )}
            </div>
          ) : (
            <div className="empty-result-panel">
              <p className="subtle">出力確認はまだ作成されていません。保存済みシートから出力確認を作成してください。</p>
            </div>
          )}
          {inspection?.output_bundle ? (
            <div className="result-summary">
              <h3>出力</h3>
              <div className="summary-grid summary-grid--compact">
                <div className="summary-primary-card">
                  <span className="field-label">出力状態</span>
                  <p className="summary-value">{String(inspection.output_bundle.status || "-")}</p>
                </div>
                <div className="summary-primary-card">
                  <span className="field-label">出力ID</span>
                  <p className="summary-value">{String(inspection.output_bundle.output_bundle_id || "-")}</p>
                </div>
                <div className="summary-primary-card">
                  <span className="field-label">作成日時</span>
                  <p className="summary-value">{formatDateTime(String(inspection.output_bundle.created_at || ""))}</p>
                </div>
              </div>
              <div className="outputs">
                <div className="output-card">
                  <span className="output-link">ラベルCSV</span>
                  <Button className="btn primary workflow-ordinary-control" type="button" onClick={() => openOutput(`/outputs/labels?order_id=${orderId}`, "ラベルCSV")}>
                    ダウンロード
                  </Button>
                  <Button className="btn ghost workflow-ordinary-control" type="button" onClick={() => loadOutputPreview("labels")} disabled={outputPreviewLoading}>
                    プレビュー
                  </Button>
                </div>
                <div className="output-card">
                  <span className="output-link">納品書HTML</span>
                  <Button className="btn primary workflow-ordinary-control" type="button" onClick={() => openHtmlOutput(`/outputs/delivery-notes/html?order_id=${orderId}`, "納品書HTML")}>
                    開く
                  </Button>
                  <Button className="btn ghost workflow-ordinary-control" type="button" onClick={() => loadOutputPreview("delivery")} disabled={outputPreviewLoading}>
                    プレビュー
                  </Button>
                </div>
                <div className="output-card">
                  <span className="output-link">FAX読取シートExcel</span>
                  <Button className="btn primary workflow-ordinary-control" type="button" onClick={() => openOutput(`/outputs/order-form-saved-sheet?order_id=${orderId}`, "FAX読取シートExcel")}>
                    ダウンロード
                  </Button>
                  <Button className="btn ghost workflow-ordinary-control" type="button" onClick={() => loadOutputPreview("order_form_saved_sheet")} disabled={outputPreviewLoading}>
                    プレビュー
                  </Button>
                </div>
                <div className="output-card">
                  <span className="output-link">総量CSV</span>
                  <Button className="btn primary workflow-ordinary-control" type="button" onClick={() => openOutput(`/outputs/manufacturing-aggregate?order_id=${orderId}`, "総量CSV")}>
                    ダウンロード
                  </Button>
                  <Button className="btn ghost workflow-ordinary-control" type="button" onClick={() => loadOutputPreview("aggregate")} disabled={outputPreviewLoading}>
                    プレビュー
                  </Button>
                </div>
              </div>
              {downloadMessage ? <p className="subtle">{downloadMessage}</p> : null}
              {outputPreviewMessage ? <p className="subtle">{outputPreviewMessage}</p> : null}
              {outputPreview ? (
                <details className="output-preview" open>
                  <summary>
                    プレビュー: {outputPreviewLabels[outputPreview.type]}
                    {outputPreview.rows.length ? ` (${outputPreview.rows.length}件)` : ""}
                  </summary>
                  <div className="table-wrap">
                    <table>
                      {outputPreview.headers.length ? (
                        <thead>
                          <tr>
                            {outputPreview.headers.map((header, idx) => (
                              <th key={`preview-head-${idx}`}>{header}</th>
                            ))}
                          </tr>
                        </thead>
                      ) : null}
                      <tbody>
                        {outputPreview.rows.map((row, rowIdx) => (
                          <tr key={`preview-row-${rowIdx}`}>
                            {row.map((cell, idx) => (
                              <td key={`preview-cell-${rowIdx}-${idx}`}>
                                {formatOutputPreviewCell(cell, outputPreview.headers[idx])}
                              </td>
                            ))}
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  </div>
                </details>
              ) : null}
            </div>
          ) : (
            <div className="empty-result-panel">
              <p className="subtle">出力確認はまだ作成されていません。保存済みシートから出力確認を作成してください。</p>
            </div>
          )}
        </section>
        ) : null}
      </section> : <p role={workflow ? "alert" : "status"}>
        {workflow ? "注文情報の版を確認できません。再読込してください。" : WORKFLOW_READ_PENDING_MESSAGE}
      </p>}

      {typeof workflow?.output_bundle_id === "string" && workflow.output_bundle_id.trim()
        && workflow.output_bundle_id === workflow.output_bundle_id.trim()
        && isPositiveWorkflowRevision(workflowRevisionRef.current?.revision) ? <OutputHistoryPanel orderId={orderId} documentId={effectiveSelectedDocumentId}
        workflowRevision={workflowRevisionRef.current?.revision ?? null} route={router.asPath}
        currentOutputBundleId={workflow?.output_bundle_id ?? null}
        inputKey={[quadContextGenerationRef.current, workingInputGenerationRef.current, sheetEditGenerationRef.current, outputEditorSignature()]}
        captureOwner={() => { const own=captureOutputInput(); return () => ownsOutputInput(own); }} /> : null}

      <section className="panel">
        <p className="step-tag">Read Only Inspection</p>
        <h2>状態と lineage</h2>
        <p className="subtle">現在の workflow state と、この注文に紐づく成果物 ID だけを表示します。詳細確認は確認専用ページを使います。</p>
        <div className="summary-grid summary-grid--compact lineage-summary">
          <div className="summary-primary-card">
            <span>現在状態</span>
            <p className="summary-value">{currentStateLabel}</p>
          </div>
          <div className="summary-primary-card">
            <span>正解OCR</span>
            <p className="summary-value">{workflow?.selected_ocr_result_id || "-"}</p>
          </div>
          <div className="summary-primary-card">
            <span>保存シート</span>
            <p className="summary-value">{workflow?.saved_sheet_id || "-"}</p>
          </div>
          <div className="summary-primary-card">
            <span>袋分け</span>
            <p className="summary-value">{workflow?.bagging_result_id || "-"}</p>
          </div>
          <div className="summary-primary-card">
            <span>出力</span>
            <p className="summary-value">{workflow?.output_bundle_id || "-"}</p>
          </div>
          <div className="summary-primary-card">
            <span>確定snapshot</span>
            <p className="summary-value">{workflow?.confirmed_snapshot_id || "-"}</p>
          </div>
        </div>
        {orderId ? (
          <Link className="ghost-link lineage-link" href={`/orders/${orderId}/inspection-v2`} onNavigate={event => { if (!navigation.allow(`/orders/${orderId}/inspection-v2`)) event.preventDefault(); }}>
            確認専用ページで見る
          </Link>
        ) : null}
        <details className="json-details" onToggle={(event) => void loadRawInspection(event.currentTarget.open)}>
          <summary>デバッグ用 raw JSON を開く</summary>
          {rawInspection ? <pre>{rawInspectionJson}</pre> : <p>読み込み中...</p>}
        </details>
      </section>

      <style jsx>{`
        @import url("https://fonts.googleapis.com/css2?family=Manrope:wght@400;600;700;800&family=Noto+Sans+JP:wght@400;600;700;800&display=swap");

        :global(body) {
          background: radial-gradient(circle at top left, #f8f4ea, #f4f7f6 40%, #eef1f0 100%);
          color: #1f2a2a;
          font-family: "Manrope", "Noto Sans JP", sans-serif;
        }

        :global(*) {
          box-sizing: border-box;
        }

        :global(.workflow-ordinary-control.MuiButton-root) {
          font: inherit;
          letter-spacing: inherit;
          text-transform: none;
          min-width: 0;
          line-height: normal;
        }
        :global(.workflow-ordinary-control.MuiInputBase-root) {
          line-height: normal;
        }
        :global(.workflow-ordinary-control.MuiInputBase-root .MuiInputBase-input) {
          background: transparent;
          border: 0;
          border-radius: 0;
          color: inherit;
          font: inherit;
          padding: 0;
        }

        .workflow-v2-page {
          background:
            radial-gradient(circle at top left, rgba(62, 110, 89, 0.14), transparent 30%),
            linear-gradient(180deg, #faf8f1 0%, #f1efe6 100%);
          min-height: 100vh;
        }
        .hero {
          display: flex;
          justify-content: space-between;
          align-items: flex-start;
          gap: 24px;
          padding: 32px 36px 18px;
        }
        .eyebrow {
          color: #6f6a5a;
          font-size: 12px;
          font-weight: 700;
          letter-spacing: 0.08em;
          margin: 0 0 8px;
          text-transform: uppercase;
        }
        h1,
        h2 {
          color: #1c2822;
          margin: 0;
        }
        .subtle {
          color: #687269;
          margin: 8px 0 0;
        }
        .panel {
          background: #ffffff;
          border: 1px solid rgba(25, 32, 30, 0.08);
          border-radius: 18px;
          box-shadow: 0 12px 26px rgba(27, 35, 33, 0.06);
          margin: 16px 36px;
          padding: 22px;
        }
        .panel-header {
          align-items: center;
          display: flex;
          justify-content: space-between;
          gap: 16px;
          margin-bottom: 12px;
        }
        .panel-header > div {
          display: flex;
          flex-direction: column;
          gap: 4px;
        }
        .state-panel {
          align-items: start;
          display: grid;
          gap: 12px;
          grid-template-columns: minmax(220px, 0.9fr) minmax(420px, 2.8fr) auto;
          padding: 16px 22px;
        }
        .state-panel-main h2 {
          font-size: 22px;
          line-height: 1.15;
        }
        .ocr-progress-inline {
          background: #edf3ef;
          border: 1px solid rgba(53, 80, 71, 0.16);
          border-radius: 999px;
          color: #355047;
          display: inline-flex;
          font-size: 13px;
          font-weight: 800;
          margin: 10px 0 0;
          padding: 6px 10px;
        }
        .state-actions,
        .row-actions {
          display: flex;
          flex-wrap: wrap;
          gap: 10px;
        }
        .step3-top-actions {
          align-items: flex-end;
          justify-content: space-between;
        }
        .step3-top-actions-left,
        .step3-top-actions-right {
          align-items: flex-end;
          display: flex;
          flex-wrap: wrap;
          gap: 10px;
        }
        .step3-top-actions-right {
          justify-content: flex-end;
          margin-left: auto;
        }
        .state-actions {
          justify-content: flex-end;
        }
        .step-page {
          display: block;
        }
        .step-nav {
          display: flex;
          gap: 10px;
          margin: 16px 36px;
          overflow-x: auto;
        }
        .step-nav-btn,
        :global(.workflow-ordinary-control.step-nav-btn) {
          background: rgba(255, 255, 255, 0.74);
          border: 1px solid rgba(54, 82, 68, 0.14);
          border-radius: 16px;
          color: #526258;
          cursor: pointer;
          display: grid;
          gap: 4px;
          flex: 1 1 0;
          min-height: 68px;
          min-width: 0;
          padding: 12px 14px;
          text-align: left;
        }
        .step-nav-btn span,
        :global(.workflow-ordinary-control.step-nav-btn span) {
          color: #a15f2d;
          font-size: 11px;
          font-weight: 800;
          letter-spacing: 0.08em;
          text-transform: uppercase;
        }
        .step-nav-btn strong,
        :global(.workflow-ordinary-control.step-nav-btn strong) {
          color: #1c2822;
          font-size: 14px;
          overflow: hidden;
          text-overflow: ellipsis;
          white-space: nowrap;
        }
        .step-nav-btn.active,
        :global(.workflow-ordinary-control.step-nav-btn.active) {
          background: #1c2822;
          border-color: #1c2822;
          box-shadow: 0 12px 28px rgba(28, 40, 34, 0.16);
        }
        .step-nav-btn.active span,
        :global(.workflow-ordinary-control.step-nav-btn.active span),
        .step-nav-btn.active strong,
        :global(.workflow-ordinary-control.step-nav-btn.active strong) {
          color: #fffdf7;
        }
        .step-tag {
          color: #a15f2d;
          font-size: 12px;
          font-weight: 800;
          margin: 0 0 8px;
        }
        .form-grid {
          display: grid;
          gap: 12px;
          grid-template-columns: repeat(2, minmax(0, 1fr));
          margin: 18px 0;
        }
        .summary-grid {
          display: grid;
          gap: 12px;
          grid-template-columns: repeat(auto-fit, minmax(200px, 1fr));
          align-items: end;
        }
        .summary-grid--compact {
          grid-template-columns: repeat(auto-fit, minmax(220px, 1fr));
          align-items: stretch;
        }
        .order-info-panel {
          padding: 14px 22px;
        }
        .order-info-panel .panel-header {
          margin-bottom: 8px;
        }
        .order-info-panel h2 {
          font-size: 22px;
          line-height: 1.15;
        }
        .order-info-panel .step-tag {
          margin-bottom: 2px;
        }
        .order-info-panel .subtle {
          font-size: 13px;
          margin-top: 2px;
        }
        .summary-grid--order-info {
          gap: 8px;
          grid-template-columns: repeat(auto-fit, minmax(130px, 1fr));
        }
        .summary-primary-card {
          background: #f8fbfa;
          border: 1px solid rgba(25, 32, 30, 0.08);
          border-radius: 12px;
          padding: 10px 12px;
        }
        .summary-grid--order-info .summary-primary-card {
          min-height: 62px;
          padding: 8px 10px;
        }
        .summary-grid--order-info .field-label {
          font-size: 11px;
          letter-spacing: 0.04em;
        }
        .summary-value {
          font-weight: 700;
          margin: 4px 0 0;
        }
        .summary-grid--order-info .summary-value {
          font-size: 16px;
          line-height: 1.15;
          margin-top: 2px;
        }
        .summary-subline {
          color: #687269;
          font-size: 12px;
          font-weight: 700;
          margin: 4px 0 0;
        }
        .summary-grid--order-info .summary-subline {
          font-size: 11px;
          line-height: 1.2;
          margin-top: 2px;
        }
        .wrap-grid {
          display: grid;
          gap: 16px;
          grid-template-columns: repeat(auto-fit, minmax(min(420px, 100%), 1fr));
          align-items: start;
          margin-top: 16px;
        }
        .bag-summary-note {
          grid-column: 1 / -1;
          margin: 0;
        }
        .date-group {
          background: #ffffff;
          border: 1px solid rgba(25, 32, 30, 0.08);
          border-radius: 14px;
          padding: 12px;
        }
        .date-group-header {
          align-items: center;
          color: #354341;
          display: flex;
          font-size: 13px;
          font-weight: 700;
          gap: 8px;
          margin-bottom: 10px;
        }
        .date-group-title {
          white-space: nowrap;
        }
        .group-count {
          background: #edf3ef;
          border-radius: 999px;
          color: #355047;
          font-size: 12px;
          font-weight: 800;
          padding: 3px 9px;
        }
        .date-group .table-wrap,
        .output-preview .table-wrap {
          max-height: 360px;
          overflow: auto;
        }
        .date-group table,
        .output-preview table {
          border-collapse: collapse;
          min-width: 620px;
          width: 100%;
        }
        .date-group th,
        .date-group td,
        .output-preview th,
        .output-preview td {
          border-bottom: 1px solid #e6dfcf;
          font-size: 12px;
          padding: 7px 8px;
          text-align: left;
          white-space: nowrap;
        }
        .date-group th,
        .output-preview th {
          background: #f7f4eb;
          color: #344238;
          font-weight: 800;
          position: sticky;
          top: 0;
          z-index: 1;
        }
        .bag-total-qty {
          color: #1f2a2a;
          font-weight: 800;
        }
        .bag-count-badge {
          align-items: center;
          background: #edf3ef;
          border-radius: 999px;
          color: #355047;
          display: inline-flex;
          font-size: 12px;
          font-weight: 800;
          justify-content: center;
          min-width: 70px;
          padding: 4px 10px;
        }
        .bag-count-badge.split {
          background: #efe6d6;
          color: #7d4a18;
        }
        .bag-calc-breakdown {
          color: #566663;
          display: inline-block;
          font-size: 12px;
          margin-left: 8px;
        }
        .bag-calc-result-cell {
          min-width: 112px;
        }
        .outputs {
          display: flex;
          flex-wrap: wrap;
          gap: 12px;
          margin-top: 16px;
        }
        .output-card {
          align-items: center;
          background: rgba(255, 255, 255, 0.9);
          border: 1px solid rgba(25, 32, 30, 0.08);
          border-radius: 14px;
          display: flex;
          flex-wrap: wrap;
          gap: 8px;
          padding: 8px;
        }
        .output-link {
          background: #fbfbf9;
          border: 1px solid rgba(25, 32, 30, 0.08);
          border-radius: 12px;
          color: inherit;
          font-weight: 800;
          padding: 10px 16px;
        }
        .output-preview,
        .empty-result-panel {
          background: #fffdf7;
          border: 1px solid rgba(25, 32, 30, 0.08);
          border-radius: 14px;
          margin-top: 16px;
          padding: 12px;
        }
        .output-preview summary {
          color: #354341;
          cursor: pointer;
          font-size: 13px;
          font-weight: 800;
          list-style: none;
          margin-bottom: 10px;
        }
        .output-preview summary::-webkit-details-marker {
          display: none;
        }
        .summary-actions {
          align-items: flex-end;
          display: flex;
          flex-wrap: wrap;
          gap: 12px;
          margin-top: 12px;
        }
        .summary-actions.compact {
          margin-top: 0;
        }
        .summary-actions .field {
          flex: 1;
          min-width: 240px;
        }
        .step1-facility-block {
          background: #f8fbfa;
          border: 1px solid rgba(25, 32, 30, 0.1);
          border-radius: 12px;
          margin: 14px 0 16px;
          padding: 12px;
        }
        .step1-current-strip {
          align-items: flex-end;
          background: #fffdf7;
          border: 1px solid #e5dece;
          border-radius: 12px;
          color: #4b5d54;
          display: flex;
          flex-wrap: wrap;
          font-size: 12px;
          font-weight: 800;
          gap: 8px;
          justify-content: space-between;
          margin-bottom: 12px;
          padding: 8px 10px;
        }
        .step1-current-pills {
          display: flex;
          flex-wrap: wrap;
          gap: 8px;
        }
        .step1-current-pills span,
        .step1-selection-summary {
          background: #eef3ef;
          border-radius: 999px;
          padding: 4px 9px;
        }
        .step1-selection-summary {
          align-items: center;
          background: #f7f4eb;
          color: #354341;
          display: flex;
          gap: 8px;
          margin-left: auto;
        }
        .step1-selection-summary span {
          color: #687269;
          font-weight: 800;
        }
        .step1-control-grid {
          display: grid;
          gap: 12px;
          grid-template-columns: minmax(320px, 0.9fr) minmax(360px, 1.1fr);
          align-items: start;
        }
        .step1-control-column {
          display: grid;
          gap: 12px;
        }
        .step1-week-range {
          display: flex;
          flex-direction: column;
          gap: 8px;
          margin-top: 10px;
        }
        .context-suggestion-card {
          align-items: flex-start;
          background: #fffaf0;
          border: 1px solid #ead7af;
          border-radius: 14px;
          display: flex;
          gap: 12px;
          justify-content: space-between;
          margin-top: 12px;
          padding: 12px;
        }
        .context-suggestion-card.compact {
          margin-top: 0;
          min-height: 98px;
        }
        .context-suggestion-card.muted {
          background: #f7f5ee;
          border-color: #e2ddcf;
        }
        .context-suggestion-card h3 {
          color: #1c2822;
          font-size: 16px;
          margin: 4px 0 0;
        }
        .context-suggestion-candidates {
          color: #5d665f;
          font-size: 12px;
          margin: 8px 0 0;
          padding-left: 18px;
        }
        .context-suggestion-candidates li + li {
          margin-top: 4px;
        }
        .field {
          display: flex;
          flex-direction: column;
          gap: 6px;
        }
        .exception-range-details {
          background: #fffdf7;
          border: 1px dashed #d7d1c0;
          border-radius: 12px;
          padding: 10px 12px;
        }
        .exception-range-details summary {
          color: #5f7b74;
          cursor: pointer;
          font-size: 12px;
          font-weight: 900;
          list-style: none;
        }
        .exception-range-details summary::-webkit-details-marker {
          display: none;
        }
        .step1-action-row {
          align-items: end;
          background: #fffdf7;
          border: 1px solid #e5dece;
          border-radius: 14px;
          display: flex;
          flex-wrap: wrap;
          gap: 12px;
          margin-top: 12px;
          padding: 12px;
        }
        .ocr-mode-field {
          min-width: 170px;
        }
        .workflow-warning {
          background: #fff8e6;
          border: 1px solid #ebd6a7;
          border-radius: 12px;
          color: #775316;
          font-size: 13px;
          font-weight: 700;
          margin: 10px 0 0;
          padding: 10px 12px;
        }
        .field-label {
          color: #5f7b74;
          font-size: 12px;
          font-weight: 800;
          letter-spacing: 0.06em;
          text-transform: uppercase;
        }
        .warning-banner {
          background: #fff8e6;
          border: 1px solid #ebd6a7;
          border-radius: 12px;
          color: #775316;
          font-size: 13px;
          margin-top: 12px;
          padding: 10px 12px;
        }
        .warning-banner p {
          margin: 0;
        }
        .warning-banner p + p {
          margin-top: 6px;
        }
        .facility-template-resolution {
          align-items: flex-start;
          border-radius: 14px;
          display: flex;
          flex-wrap: wrap;
          gap: 14px;
          justify-content: space-between;
          margin-top: 12px;
          padding: 14px;
        }
        .facility-template-resolution.blocked {
          background: #fff1e8;
          border: 1px solid #e8b48f;
        }
        .facility-template-resolution.resolved {
          background: #eef8f1;
          border: 1px solid #b8dbc4;
        }
        .facility-template-resolution-copy {
          min-width: 260px;
          flex: 1;
        }
        .facility-template-resolution-copy strong {
          color: #1c2822;
          display: block;
          font-size: 14px;
          margin-bottom: 4px;
        }
        .facility-template-resolution-copy p {
          margin: 0;
        }
        .facility-template-register {
          display: flex;
          flex: 1;
          flex-wrap: wrap;
          gap: 10px;
          min-width: 320px;
        }
        .facility-template-register .toolbar-field {
          flex: 1;
          min-width: 260px;
        }
        .facility-template-register .subtle {
          flex-basis: 100%;
        }
        .facility-template-editor {
          background: #fffdf7;
          border: 1px solid rgba(25, 32, 30, 0.1);
          border-radius: 14px;
          margin-top: 12px;
          padding: 14px;
        }
        .facility-template-editor-header {
          align-items: flex-start;
          display: flex;
          justify-content: space-between;
          gap: 12px;
        }
        .facility-template-editor-header strong {
          color: #1c2822;
          display: block;
          font-size: 14px;
          margin-bottom: 4px;
        }
        .facility-template-editor-body {
          display: grid;
          gap: 12px;
          margin-top: 12px;
        }
        .facility-template-callout {
          background: #fff8e6;
          border: 1px solid #ebd6a7;
          border-radius: 12px;
          color: #775316;
          font-size: 13px;
          padding: 10px 12px;
        }
        .facility-template-callout p {
          margin: 0;
        }
        .facility-template-actions,
        .facility-template-row-actions {
          align-items: center;
          display: flex;
          flex-wrap: wrap;
          gap: 8px;
        }
        .facility-template-actions .input,
        :global(.facility-template-actions .workflow-ordinary-control.input) {
          min-width: 180px;
        }
        .facility-template-table-wrap {
          border: 1px solid #d7d1c0;
          border-radius: 12px;
          max-height: 420px;
          overflow: auto;
        }
        .facility-template-table {
          border-collapse: collapse;
          min-width: 920px;
          width: 100%;
        }
        .facility-template-table th,
        .facility-template-table td {
          border-bottom: 1px solid #e5dece;
          font-size: 12px;
          padding: 7px 8px;
          vertical-align: top;
        }
        .facility-template-table th {
          background: #f4eddd;
          color: #405045;
          font-weight: 800;
          position: sticky;
          text-align: left;
          top: 0;
          z-index: 1;
        }
        .facility-template-table .input,
        :global(.facility-template-table .workflow-ordinary-control.input) {
          min-width: 120px;
          padding: 7px 8px;
        }
        .expanded-cell-toggle {
          min-width: 170px;
        }
        .pdf-preview-panel {
          border: 1px solid #d7d1c0;
          border-radius: 16px;
          margin: 18px 0;
          overflow: hidden;
          background: #fffdf7;
        }
        .pdf-preview-header {
          align-items: center;
          border-bottom: 1px solid #e5dece;
          display: flex;
          justify-content: space-between;
          gap: 16px;
          padding: 14px 16px;
        }
        .pdf-preview-header h3 {
          color: #1c2822;
          margin: 0;
        }
        .pdf-frame {
          background: #fff;
          border: 1px solid #ddd;
          border-radius: 12px;
          display: block;
          height: 520px;
          width: 100%;
        }
        .pdf-frame-wide {
          min-height: 640px;
        }
        .pdf-placeholder {
          align-items: center;
          color: #687269;
          background: #f9f7f2;
          display: flex;
          font-weight: 800;
          height: 420px;
          justify-content: center;
        }
        label {
          color: #455248;
          display: grid;
          font-size: 13px;
          font-weight: 700;
          gap: 6px;
        }
        input,
        select,
        textarea,
        :global(.workflow-ordinary-control.MuiInputBase-root) {
          background: #fffdf7;
          border: 1px solid #d7d1c0;
          border-radius: 12px;
          color: #1c2822;
          font: inherit;
          padding: 10px 12px;
        }
        textarea,
        :global(.workflow-ordinary-control.MuiInputBase-multiline) {
          font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
          min-height: 260px;
          width: 100%;
        }
        .sheet-table-wrap {
          border: 1px solid #d7d1c0;
          border-radius: 14px;
          margin-top: 16px;
          max-height: 72vh;
          overflow: auto;
        }
        .step3-workspace {
          display: grid;
          gap: 16px;
          margin-top: 16px;
        }
        .step3-workspace.side-by-side {
          grid-template-columns: minmax(680px, 1.18fr) minmax(470px, 0.82fr);
        }
        .step3-workspace.stacked {
          grid-template-columns: 1fr;
        }
        .step3-overlay-pane,
        .step3-sheet-pane {
          border: 1px solid #d7d1c0;
          border-radius: 16px;
          overflow: hidden;
          background: #fffdf7;
          min-width: 0;
        }
        .step3-overlay-canvas {
          background: #fff;
          max-height: 82vh;
          overflow: auto;
          position: relative;
        }
        .step3-overlay-image {
          display: block;
          min-width: 920px;
          width: 100%;
        }
        .step3-overlay-pdf {
          background: #fff;
          border: 0;
          display: block;
          height: 82vh;
          min-height: 760px;
          min-width: 920px;
          width: 100%;
        }
        .overlay-row-highlight,
        .overlay-col-highlight,
        .overlay-cell-highlight {
          pointer-events: none;
          position: absolute;
          z-index: 3;
        }
        .overlay-row-highlight {
          background: rgba(255, 192, 64, 0.22);
          border: 2px solid rgba(222, 139, 28, 0.5);
        }
        .overlay-col-highlight {
          background: rgba(69, 142, 255, 0.18);
          border: 2px solid rgba(38, 110, 214, 0.45);
        }
        .overlay-cell-highlight {
          border: 3px solid #e6532e;
          box-shadow: 0 0 0 2px rgba(255, 255, 255, 0.78);
        }
        .overlay-cursor-caption {
          border-radius: 999px;
          box-shadow: 0 6px 18px rgba(21, 28, 24, 0.16);
          font-size: 13px;
          font-weight: 900;
          left: 12px;
          padding: 7px 10px;
          position: sticky;
          top: 12px;
          z-index: 4;
        }
        .overlay-cursor-caption.ready {
          background: rgba(255, 247, 209, 0.94);
          color: #b53018;
        }
        .overlay-cursor-caption.missing {
          background: rgba(232, 238, 244, 0.94);
          color: #46515a;
        }
        .sheet-review-overlay {
          inset: 0;
          pointer-events: none;
          position: absolute;
          z-index: 5;
        }
        .sheet-review-value {
          color: #c42d1c;
          font-size: 16px;
          font-weight: 950;
          line-height: 1;
          padding: 0;
          position: absolute;
          text-align: center;
          transform: translateX(-100%);
          text-shadow: 0 1px 1px rgba(255, 255, 255, 0.8);
          white-space: nowrap;
        }
        .sheet-review-fallback-note {
          background: rgba(255, 247, 232, 0.92);
          border: 1px solid #ead6b0;
          border-radius: 999px;
          color: #8b5b1f;
          font-size: 12px;
          font-weight: 800;
          left: 12px;
          padding: 7px 10px;
          position: absolute;
          top: 12px;
        }
        .pre-save-checks {
          align-self: center;
          background: #fff7e8;
          border: 1px solid #ead6b0;
          border-radius: 999px;
          color: #8b5b1f;
          font-size: 12px;
          font-weight: 800;
          padding: 7px 10px;
        }
        .pre-save-checks.ready {
          background: #edf3ef;
          border-color: rgba(47, 125, 82, 0.24);
          color: #2f7d52;
        }
        .sheet-toolbar {
          border-bottom: 1px solid #e5dece;
          display: grid;
          gap: 10px;
          padding: 12px;
        }
        .toolbar-row {
          align-items: end;
          display: flex;
          flex-wrap: wrap;
          gap: 10px;
        }
        .toolbar-field {
          display: grid;
          gap: 5px;
          min-width: 150px;
        }
        .toolbar-field span {
          color: #5f7b74;
          font-size: 11px;
          font-weight: 800;
        }
        .compact-input,
        :global(.workflow-ordinary-control.compact-input) {
          max-width: 120px;
          min-height: 38px;
          padding: 8px 10px;
        }
        .ocr-run-options {
          background: #f8fbfa;
          border: 1px solid rgba(25, 32, 30, 0.1);
          border-radius: 14px;
          display: flex;
          flex-wrap: wrap;
          gap: 10px;
          padding: 10px;
          width: 100%;
        }
        .ocr-run-options.compact {
          margin-top: 12px;
        }
        .inline-details {
          flex-basis: 100%;
        }
        .inline-details summary {
          cursor: pointer;
          font-weight: 800;
        }
        .ocr-llm-prompt-textarea,
        :global(.workflow-ordinary-control.ocr-llm-prompt-textarea) {
          margin-top: 8px;
          min-height: 120px;
          width: 100%;
        }
        .sheet-table {
          border-collapse: separate;
          border-spacing: 0;
          min-width: 100%;
          width: max-content;
        }
        .compact-sheet-table {
          font-size: 11px;
        }
        .sheet-table th,
        .sheet-table td {
          border-bottom: 1px solid #e5dece;
          border-right: 1px solid #e5dece;
          padding: 0;
        }
        .sheet-table th {
          background: #f4eddd;
          color: #405045;
          font-size: 11px;
          min-width: 52px;
          padding: 6px 6px;
          position: sticky;
          top: 0;
          z-index: 1;
        }
        .sheet-table th:first-child {
          left: 0;
          min-width: 34px;
          position: sticky;
          z-index: 2;
        }
        .sheet-table .sheet-row-index-col {
          max-width: 34px;
          min-width: 34px;
          width: 34px;
        }
        .sheet-table tbody tr.sheet-row-date-boundary th,
        .sheet-table tbody tr.sheet-row-date-boundary td {
          border-top: 3px solid #7f8790;
        }
        .sheet-table tbody tr.sheet-row-daypart-boundary th,
        .sheet-table tbody tr.sheet-row-daypart-boundary td {
          border-top: 2px solid #aeb7bf;
        }
        .sheet-table tbody tr.sheet-row-morning th,
        .sheet-table tbody tr.sheet-row-morning td,
        .sheet-table tbody tr.sheet-row-morning td input {
          background: #fff7e8;
        }
        .sheet-table tbody tr.sheet-row-noon th,
        .sheet-table tbody tr.sheet-row-noon td,
        .sheet-table tbody tr.sheet-row-noon td input {
          background: #edf7ff;
        }
        .sheet-table tbody tr.sheet-row-evening th,
        .sheet-table tbody tr.sheet-row-evening td,
        .sheet-table tbody tr.sheet-row-evening td input {
          background: #eff9ee;
        }
        .sheet-table tbody th {
          top: auto;
        }
        .sheet-table td.sticky-structural-col,
        .sheet-table th.sticky-structural-col {
          position: sticky;
          z-index: 2;
        }
        .sheet-table thead th.sticky-structural-col {
          z-index: 3;
        }
        .sheet-quantity-actions {
          display: grid;
          gap: 3px;
          font-size: 11px;
          color: #8a4b12;
          padding: 3px;
        }
        .sheet-quantity-actions button {
          padding: 2px 3px;
          white-space: normal;
        }
        .sheet-input-wrap {
          position: relative;
        }
        .sheet-table td input {
          background: #fffdf7;
          border: 0;
          border-radius: 0;
          min-width: 48px;
          padding: 4px 5px;
          width: 100%;
        }
        .sheet-table th.sheet-col-date,
        .sheet-table td.sheet-col-date,
        .sheet-table td.sheet-col-date .sheet-input-wrap,
        .sheet-table td.sheet-col-date input {
          min-width: 52px;
          width: 52px;
        }
        .sheet-table th.sheet-col-daypart,
        .sheet-table td.sheet-col-daypart,
        .sheet-table td.sheet-col-daypart .sheet-input-wrap,
        .sheet-table td.sheet-col-daypart input {
          min-width: 42px;
          width: 42px;
        }
        .sheet-table th.sheet-col-menu,
        .sheet-table td.sheet-col-menu,
        .sheet-table td.sheet-col-menu .sheet-input-wrap,
        .sheet-table td.sheet-col-menu input {
          min-width: 170px;
          width: 170px;
        }
        .sheet-table th.sheet-col-quantity,
        .sheet-table td.sheet-col-quantity,
        .sheet-table td.sheet-col-quantity .sheet-input-wrap,
        .sheet-table td.sheet-col-quantity input {
          min-width: 58px;
          width: 58px;
        }
        .sheet-table td.sticky-structural-col input {
          background: inherit;
        }
        .sheet-table input[readonly] {
          color: #344238;
          cursor: default;
          font-weight: 700;
        }
        .confidence-high input {
          color: #111827;
          font-weight: 800;
        }
        .confidence-medium input {
          color: #0a6b89;
        }
        .confidence-low input {
          color: #a15f2d;
        }
        .below-confidence-threshold {
          opacity: 0.5;
        }
        .sheet-overlay-suggestion {
          color: #d7351d;
          font-size: 11px;
          font-weight: 900;
          position: absolute;
          right: 2px;
          top: -8px;
          z-index: 2;
        }
        .sheet-cell-candidate {
          border-radius: 999px;
          font-size: 10px;
          font-weight: 900;
          left: 2px;
          max-width: calc(100% - 4px);
          overflow: hidden;
          padding: 1px 5px;
          pointer-events: none;
          position: absolute;
          text-overflow: ellipsis;
          top: -9px;
          white-space: nowrap;
          z-index: 3;
        }
        .sheet-cell-candidate-ai {
          background: rgba(221, 246, 255, 0.94);
          color: #075985;
        }
        .sheet-cell-candidate-anomaly {
          background: rgba(255, 237, 213, 0.96);
          color: #b45309;
          top: 23px;
        }
        .sheet-table td.sheet-auto-edit-candidate,
        .sheet-table td.sheet-auto-edit-candidate input {
          background: #e0f7ff !important;
        }
        .sheet-table td.sheet-auto-edit-selected {
          box-shadow: inset 0 0 0 3px #0284c7;
        }
        .sheet-table td.sheet-anomaly-high,
        .sheet-table td.sheet-anomaly-high input {
          background: #ffd9cc !important;
        }
        .sheet-table td.sheet-anomaly-medium,
        .sheet-table td.sheet-anomaly-medium input {
          background: #fff0b8 !important;
        }
        .sheet-table td.sheet-anomaly-low,
        .sheet-table td.sheet-anomaly-low input {
          background: #e8f0ff !important;
        }
        .sheet-table td.sheet-anomaly-selected {
          box-shadow: inset 0 0 0 3px #e6532e;
        }
        .sheet-table td.sheet-auto-edit-selected.sheet-anomaly-selected {
          box-shadow: inset 0 0 0 3px #0284c7, inset 0 0 0 6px #e6532e;
        }
        .llm-review-panel,
        .anomaly-review-panel {
          background: #fff8e8;
          border: 1px solid #e8d6af;
          border-radius: 14px;
          display: grid;
          gap: 8px;
          margin-top: 10px;
          padding: 12px;
        }
        .anomaly-table-wrap {
          max-height: 360px;
          overflow: auto;
        }
        .anomaly-table {
          border-collapse: collapse;
          font-size: 12px;
          min-width: 1080px;
          width: 100%;
        }
        .anomaly-table th,
        .anomaly-table td {
          border-bottom: 1px solid #eadfcb;
          padding: 7px 8px;
          text-align: left;
          vertical-align: top;
        }
        .anomaly-table tr.anomaly-high td {
          background: #fff0e8;
        }
        .anomaly-table tr.anomaly-medium td {
          background: #fff8e8;
        }
        .anomaly-table tbody tr {
          cursor: pointer;
        }
        .anomaly-table tr.selected-anomaly-row td {
          box-shadow: inset 0 -2px 0 #e6532e, inset 0 2px 0 #e6532e;
        }
        .auto-edit-table tbody tr {
          cursor: pointer;
        }
        .auto-edit-table tr.auto-edit-candidate-row td {
          background: #f0fbff;
        }
        .auto-edit-table tr.selected-auto-edit-row td {
          box-shadow: inset 0 -2px 0 #0284c7, inset 0 2px 0 #0284c7;
        }
        .anomaly-menu-cell {
          min-width: 180px;
        }
        .step3-anomaly-table-wrap {
          max-height: 260px;
        }
        .anomaly-review-panel.ok {
          background: #edf7ef;
          border-color: #c8e1cc;
        }
        .anomaly-review-panel.pending {
          background: #f5f1e7;
          border-color: #ddd5c2;
        }
        .llm-review-header {
          align-items: center;
          display: flex;
          gap: 12px;
          justify-content: space-between;
        }
        .llm-review-list {
          display: grid;
          gap: 6px;
          list-style: none;
          margin: 0;
          padding: 0;
        }
        .llm-review-list li {
          background: rgba(255, 253, 247, 0.82);
          border-radius: 10px;
          cursor: pointer;
          padding: 8px 10px;
        }
        .llm-review-list li.auto-edit-candidate-row {
          border-left: 4px solid #38bdf8;
        }
        .llm-review-list li.selected-auto-edit-row {
          background: #e0f7ff;
          box-shadow: inset 0 0 0 2px #0284c7;
        }
        .candidate-location {
          color: #075985;
          display: inline-block;
          font-weight: 900;
          margin-right: 8px;
        }
        .candidate-change {
          color: #0f172a;
          display: inline-block;
          font-weight: 800;
          margin-right: 6px;
        }
        .row-apply-button,
        :global(.workflow-ordinary-control.row-apply-button) {
          margin-left: 8px;
          vertical-align: middle;
        }
        .llm-review-list li.anomaly-high {
          box-shadow: inset 4px 0 0 #d7351d;
        }
        .llm-review-list li.anomaly-medium {
          box-shadow: inset 4px 0 0 #d58b2c;
        }
        .json-details {
          margin-top: 16px;
        }
        .json-details summary {
          color: #687269;
          cursor: pointer;
          font-weight: 800;
          margin-bottom: 10px;
        }
        .btn,
        :global(.workflow-ordinary-control.btn),
        .ghost-link {
          align-items: center;
          background: #f0eadc;
          border: 0;
          border-radius: 999px;
          color: #1c2822;
          cursor: pointer;
          display: inline-flex;
          font-weight: 800;
          justify-content: center;
          min-height: 40px;
          padding: 0 16px;
          text-decoration: none;
        }
        .btn.primary,
        :global(.workflow-ordinary-control.btn.primary) {
          background: #1c2822;
          color: #fffdf7;
        }
        .btn.ghost,
        :global(.workflow-ordinary-control.btn.ghost) {
          background: #ebe5d5;
        }
        .btn.ghost.active,
        :global(.workflow-ordinary-control.btn.ghost.active) {
          background: #f4c78d;
          color: #1c2822;
        }
        .btn.tiny,
        :global(.workflow-ordinary-control.btn.tiny) {
          font-size: 12px;
          min-height: 30px;
          padding: 0 10px;
        }
        .btn.danger,
        :global(.workflow-ordinary-control.btn.danger) {
          background: #f5d5cb;
          color: #8a2c18;
        }
        .btn:disabled,
        :global(.workflow-ordinary-control.btn:disabled) {
          cursor: not-allowed;
          opacity: 0.48;
        }
        .notice {
          border-radius: 14px;
          font-weight: 700;
          margin: 12px 36px;
          padding: 12px 16px;
        }
        .notice.success {
          background: #e7f4e8;
          color: #24552b;
        }
        .notice.error {
          background: #f8dfd8;
          color: #8a2c18;
        }
        .notice.warning {
          background: #fff3d8;
          color: #7a4a0f;
        }
        .inline-action-btn,
        :global(.workflow-ordinary-control.inline-action-btn) {
          background: #fffdf7;
          border: 1px solid #c9bda2;
          border-radius: 999px;
          color: #162019;
          cursor: pointer;
          font-weight: 800;
          margin-left: 10px;
          padding: 4px 10px;
        }
        .quad-review-summary {
          background: #fbf7ed;
          border: 1px solid #ddd5c2;
          border-radius: 14px;
          display: grid;
          gap: 10px;
          grid-template-columns: 120px 1fr 1fr 1.4fr;
          margin: 14px 0;
          padding: 12px;
        }
        .quad-review-summary p {
          margin: 2px 0 0;
        }
        .quad-review-actions {
          align-items: center;
          display: flex;
          flex-wrap: wrap;
          gap: 10px;
          margin: 12px 0;
        }
        .quad-order-guide {
          align-items: center;
          background: #fbf7ed;
          border: 1px solid #ddd5c2;
          border-radius: 14px;
          display: flex;
          gap: 16px;
          justify-content: space-between;
          margin: 12px 0;
          padding: 12px;
        }
        .quad-order-guide .workflow-warning {
          margin: 0 0 6px;
        }
        .quad-order-diagram {
          flex: 0 0 220px;
          height: 150px;
        }
        .quad-order-box {
          fill: #fffdf7;
          stroke: #162019;
          stroke-width: 3;
        }
        .quad-order-arrow {
          fill: none;
          stroke: #58766c;
          stroke-linecap: round;
          stroke-width: 4;
        }
        .quad-order-arrow-head {
          fill: #58766c;
        }
        .quad-order-point circle {
          fill: #2f7dff;
          stroke: #fffdf7;
          stroke-width: 4;
        }
        .quad-order-point text {
          fill: #fffdf7;
          font-size: 13px;
          font-weight: 900;
          text-anchor: middle;
        }
        .quad-review-canvas-wrap {
          background: #ffffff;
          border: 1px solid #ddd5c2;
          border-radius: 16px;
          max-height: 78vh;
          overflow: auto;
        }
        .quad-review-canvas {
          position: relative;
          width: min(100%, 1120px);
        }
        .quad-review-canvas img {
          display: block;
          width: 100%;
        }
        .quad-clickable-image {
          cursor: crosshair;
        }
        .quad-review-canvas svg {
          inset: 0;
          pointer-events: none;
          position: absolute;
          width: 100%;
          height: 100%;
        }
        .quad-estimate-polygon {
          fill: rgba(236, 74, 55, 0.08);
          stroke: #ec4a37;
          stroke-width: 6;
        }
        .quad-active-polyline {
          fill: none;
          stroke: #2f7dff;
          stroke-width: 8;
        }
        .quad-estimate-point {
          fill: #ec4a37;
          stroke: #fff;
          stroke-width: 5;
        }
        .quad-manual-point {
          fill: #2f7dff;
          stroke: #fff;
          stroke-width: 5;
        }
        .quad-point-label {
          fill: #162019;
          font-size: 42px;
          font-weight: 900;
          paint-order: stroke;
          stroke: #fffdf7;
          stroke-width: 8;
        }
        .header-axis-canvas-wrap {
          background: #ffffff;
          border: 1px solid #ddd5c2;
          border-radius: 16px;
          max-height: 76vh;
          overflow: auto;
        }
        .header-axis-timeout-control {
          align-items: center;
          background: rgba(255, 255, 255, 0.78);
          border: 1px solid rgba(54, 82, 68, 0.14);
          border-radius: 999px;
          color: #526258;
          display: inline-flex;
          font-size: 12px;
          font-weight: 800;
          gap: 6px;
          padding: 6px 10px;
        }
        .header-axis-timeout-control input,
        :global(.header-axis-timeout-control .workflow-ordinary-control.MuiInputBase-root) {
          background: #fffdf7;
          border: 1px solid #d8cdb6;
          border-radius: 10px;
          color: #1c2822;
          font-size: 13px;
          font-weight: 900;
          padding: 6px 8px;
          width: 76px;
        }
        .header-axis-canvas {
          min-width: 1120px;
          position: relative;
          width: 100%;
        }
        .header-axis-canvas img {
          display: block;
          width: 100%;
        }
        .header-axis-canvas svg {
          cursor: ew-resize;
          inset: 0;
          position: absolute;
          width: 100%;
          height: 100%;
          touch-action: none;
        }
        .header-axis-line {
          stroke: rgba(45, 65, 80, 0.45);
          stroke-width: 2;
          cursor: ew-resize;
        }
        .header-axis-line.selected {
          stroke: rgba(0, 104, 255, 0.92);
          stroke-width: 7;
        }
        .header-axis-point {
          cursor: ew-resize;
          fill: #475569;
          stroke: #fff;
          stroke-width: 3;
        }
        .header-axis-point.selected {
          fill: #0068ff;
          stroke: #fff;
          stroke-width: 5;
        }
        .header-axis-label {
          fill: #1c2822;
          font-size: 18px;
          font-weight: 900;
          paint-order: stroke;
          stroke: #fffdf7;
          stroke-width: 5;
        }
        .header-axis-label.selected {
          fill: #0068ff;
        }
        .row-axis-canvas-wrap {
          background: #ffffff;
          border: 1px solid #ddd5c2;
          border-radius: 16px;
          max-height: 76vh;
          overflow: auto;
        }
        .row-axis-canvas {
          min-width: 1120px;
          position: relative;
          width: 100%;
        }
        .row-axis-canvas img {
          display: block;
          width: 100%;
        }
        .row-axis-canvas svg {
          cursor: ns-resize;
          inset: 0;
          position: absolute;
          width: 100%;
          height: 100%;
          touch-action: none;
        }
        .row-axis-line {
          stroke: rgba(45, 65, 80, 0.45);
          stroke-width: 2;
          cursor: ns-resize;
        }
        .row-axis-line.selected {
          stroke: rgba(0, 104, 255, 0.92);
          stroke-width: 7;
        }
        .row-axis-point {
          cursor: ns-resize;
          fill: #475569;
          stroke: #fff;
          stroke-width: 3;
        }
        .row-axis-point.selected {
          fill: #0068ff;
          stroke: #fff;
          stroke-width: 5;
        }
        .row-axis-label {
          fill: #1c2822;
          font-size: 18px;
          font-weight: 900;
          paint-order: stroke;
          stroke: #fffdf7;
          stroke-width: 5;
        }
        .row-axis-label.selected {
          fill: #0068ff;
        }
        .ocr-result-list {
          display: grid;
          gap: 12px;
          margin-top: 16px;
        }
        .ocr-card {
          align-items: flex-start;
          background: #fffdf7;
          border: 1px solid #ddd5c2;
          border-radius: 14px;
          display: flex;
          gap: 16px;
          justify-content: space-between;
          padding: 14px;
        }
        .ocr-card.selected {
          border-color: #2f7d52;
          box-shadow: inset 4px 0 0 #2f7d52;
        }
        .ocr-card-body {
          display: grid;
          gap: 12px;
          grid-template-columns: minmax(220px, 0.34fr) minmax(680px, 1fr);
          min-width: 0;
          flex: 1;
        }
        .ocr-overlay-preview-card {
          background: #ffffff;
          border: 1px solid rgba(25, 32, 30, 0.1);
          border-radius: 14px;
          overflow: hidden;
        }
        .preview-header {
          align-items: center;
          border-bottom: 1px solid #e5dece;
          display: flex;
          justify-content: space-between;
          gap: 12px;
          padding: 10px 12px;
        }
        .preview-header-actions {
          align-items: center;
          display: flex;
          flex-wrap: wrap;
          gap: 8px;
          justify-content: flex-end;
        }
        .preview-mode-toggle {
          background: #f3efe5;
          border: 1px solid #ded5c2;
          border-radius: 999px;
          display: inline-flex;
          gap: 2px;
          padding: 3px;
        }
        .preview-mode-toggle button,
        :global(.preview-mode-toggle .workflow-ordinary-control) {
          background: transparent;
          border: 0;
          border-radius: 999px;
          color: #516056;
          cursor: pointer;
          font-size: 12px;
          font-weight: 900;
          padding: 7px 10px;
        }
        .preview-mode-toggle button.active,
        :global(.preview-mode-toggle .workflow-ordinary-control.active) {
          background: #1b2a22;
          color: #fffdf7;
        }
        .ocr-overlay-preview-image {
          background: #ffffff;
          display: block;
          max-height: 78vh;
          object-fit: contain;
          width: 100%;
        }
        .ocr-overlay-preview-pdf {
          background: #fff;
          border: 0;
          display: block;
          height: 580px;
          width: 100%;
        }
        .digest {
          color: #8a826e;
          font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
          font-size: 11px;
          margin: 6px 0 0;
          word-break: break-all;
        }
        pre {
          background: #162019;
          border-radius: 14px;
          color: #e9f1e7;
          font-size: 12px;
          max-height: 360px;
          overflow: auto;
          padding: 14px;
        }
        @media (max-width: 980px) {
          .hero,
          .state-panel {
            display: block;
          }
          .step-nav,
          .form-grid,
          .step1-control-grid,
          .step3-workspace.side-by-side,
          .quad-review-summary,
          .ocr-card-body {
            grid-template-columns: 1fr;
          }
          .step3-overlay-image {
            min-width: 720px;
          }
          .panel,
          .notice {
            margin-left: 16px;
            margin-right: 16px;
          }
        }
      `}</style>
    </main>
    </ThemeProvider>
  );
}
