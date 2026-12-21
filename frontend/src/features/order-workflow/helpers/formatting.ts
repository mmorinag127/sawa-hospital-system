import type { WorkflowV2, OrderVersion, OrderDetail, PreSaveChecks, PreSaveStatus, QuadReviewPayload, HeaderAxisReviewPayload, RecognitionReviewPayload, RowAxisReviewPayload, FacilitySuggestionCandidate, ContextSuggestion, OcrResult, InspectionPayload, SheetPayload, OcrNumericCellItem, SheetAutoEditPatch, SheetAutoEditResult, SheetAnomalyWarning, TargetCellMapItem, OverlayBox, ConfidenceDisplayMode, Step3LayoutMode, OcrPreviewMode, OcrRunMode, OutputPreviewType, OutputPreview, LlmPromptPreset, FacilityOption, FacilityTemplateStatus, ExpandedCellCopyMode, FacilityTemplateColumn, WeekOption, WorkflowRevisionToken } from "../../../features/orders/workflowTypes";
import {
  deriveWeekValueFromCalendarRange,
  formatWeekLabel,
  isConcreteWeekValue,
  normalizeConcreteWeekValue,
  normalizeWeekValue,
} from "../../../features/orders/orderDetailUtils";


export const formatJson = (value: unknown) => JSON.stringify(value ?? null, null, 2);

export const formatApiError = (err: any, fallback: string) => {
  const reviewError = err?.response?.data?.detail;
  if (reviewError?.error === "menu_amount_unresolved" || reviewError === "menu_amount_unresolved")
    return describeWorkflowBlocker("menu_amount_unresolved");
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

export const normalizeExpandedCellCopyMode = (value?: unknown): ExpandedCellCopyMode => {
  const normalized = String(value || "").trim().toLowerCase();
  if (normalized === "enabled" || normalized === "disabled" || normalized === "auto") return normalized;
  return "auto";
};

export const stateLabel = (state?: string | null) => {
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

export const describeWorkflowBlocker = (code: string) => {
  const normalized = String(code || "").trim();
  const labels: Record<string, string> = {
    sheet_quantity_review_required: "未確定の数量があります。Step3で原本を確認し、数字を入力するか空欄として確認してください。",
    menu_amount_unresolved: "月次メニューの一人量または単位を確認してください。月次メニューで対象献立の「1人前数量」と「単位」を修正し、献立の対応が不明な場合はメニュールールを確認してください。未登録の付け合わせは「メニューマスター」の「新規追加」で添え名を入力し、「単位」と「1人前数量」を登録してください。設定を保存したら注文を開き直し、「出力確認を作成」を押してください。",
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

// Older API responses predate server-provided navigation.
export const stepIndexForState = (state?: string | null) => {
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

export const formatFacilityLabel = (facility: FacilityOption) => {
  if (!facility.name) return facility.id;
  return `${facility.name} (${facility.id})`;
};

export const weekValueFromRange = (weekStart?: string | null, weekEnd?: string | null) =>
  normalizeConcreteWeekValue(deriveWeekValueFromCalendarRange(weekStart || "", weekEnd || ""));

export const weekRangeFromValue = (value?: string | null) => {
  const normalized = normalizeConcreteWeekValue(value);
  const match = normalized.match(/^\d{4}-\d{2}@(\d{4}-\d{2}-\d{2})~(\d{4}-\d{2}-\d{2})$/);
  if (!match) return { week_start: "", week_end: "" };
  return { week_start: match[1], week_end: match[2] };
};

export const formatElapsedSeconds = (value?: number | null) => {
  if (typeof value !== "number" || Number.isNaN(value)) return "未計測";
  if (value < 60) return `${value.toFixed(1)}秒`;
  const minutes = Math.floor(value / 60);
  const seconds = Math.round(value - minutes * 60);
  return `${minutes}分${String(seconds).padStart(2, "0")}秒`;
};

export const formatOcrProgress = (workflow?: WorkflowV2 | null) => {
  const job = workflow?.ocr_job;
  if (!job) return "-";
  const step = typeof job.progress_step === "number" ? job.progress_step : null;
  const total = typeof job.progress_total === "number" ? job.progress_total : null;
  const label = String(job.progress_label || job.processing_stage || "").trim();
  if (step && total) return `${step}/${total}${label ? ` ${label}` : ""}`;
  return label || String(job.status || "-");
};

export const formatDateTime = (value?: string | null) => {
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

export const contextSuggestionWeekValue = (suggestion?: ContextSuggestion | null) => (
  normalizeConcreteWeekValue(suggestion?.week_code)
  || weekValueFromRange(suggestion?.week_start, suggestion?.week_end)
);

export const contextSuggestionWeekLabel = (suggestion?: ContextSuggestion | null) => {
  const value = contextSuggestionWeekValue(suggestion);
  return formatWeekLabel(value) || suggestion?.week_label || value || "未推定";
};

export const formatFacilityCandidate = (candidate: FacilitySuggestionCandidate) => {
  const id = String(candidate.facility_id || candidate.id || "").trim();
  const name = String(candidate.facility_name || candidate.name || "").trim();
  const score = candidate.score === undefined || candidate.score === null ? "" : ` / score ${candidate.score}`;
  const reason = candidate.reason ? ` / ${candidate.reason}` : "";
  return `${name || id || "施設候補"}${id && name ? ` (${id})` : ""}${score}${reason}`;
};

export const formatAiStatus = (status: unknown) => {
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
