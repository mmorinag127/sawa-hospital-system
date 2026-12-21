import { Button, Checkbox, Dialog, DialogActions, DialogContent, DialogTitle, Input, NativeSelect, TextField } from "@mui/material";
import {
  deriveWeekValueFromCalendarRange,
  formatWeekLabel,
  isConcreteWeekValue,
  normalizeConcreteWeekValue,
  normalizeWeekValue,
} from "../../../features/orders/orderDetailUtils";
import { resolveCanonicalFacility, canonicalFacilityResolutionMessage, isPositiveWorkflowRevision, sameRecordedValue, sameQuadOverrideSource, workflowRevisionTokenFromRead } from "../../../features/orders/workflowContracts";
import type { WorkflowV2, OrderVersion, OrderDetail, PreSaveChecks, PreSaveStatus, QuadReviewPayload, HeaderAxisReviewPayload, RecognitionReviewPayload, RowAxisReviewPayload, FacilitySuggestionCandidate, ContextSuggestion, OcrResult, InspectionPayload, SheetPayload, OcrNumericCellItem, SheetAutoEditPatch, SheetAutoEditResult, SheetAnomalyWarning, TargetCellMapItem, OverlayBox, ConfidenceDisplayMode, Step3LayoutMode, OcrPreviewMode, OcrRunMode, OutputPreviewType, OutputPreview, LlmPromptPreset, FacilityOption, FacilityTemplateStatus, ExpandedCellCopyMode, FacilityTemplateColumn, WeekOption, WorkflowRevisionToken } from "../../../features/orders/workflowTypes";
import Link from "next/link";
import { formatDateTime, weekValueFromRange, contextSuggestionWeekLabel, formatFacilityCandidate, formatFacilityLabel } from "../helpers/formatting";
import { llmPromptPresetLabels } from "../constants";
import type { WorkflowPanelProps } from "../types";
import { FacilityTemplateEditor } from "./FacilityTemplateEditor";
import { OriginalPdfPanel } from "./OriginalPdfPanel";

export function ContextPanel({ controller }: WorkflowPanelProps<"contextPanel">) {
  const { orderId, workflow, orderDetail, faxHistoryLoading, contextForm, setContextForm, weekDraft, weekOptions, weekOptionsLoading, weekOptionsError, facilityOptions, facilityOptionsLoading, facilityOptionsError, facilityTemplateStatus, facilityTemplateColumnDraft, facilityTemplateMessage, facilityTemplateSaving, showFacilityTemplateEditor, setShowFacilityTemplateEditor, facilityTemplateSwapLeft, setFacilityTemplateSwapLeft, facilityTemplateSwapRight, setFacilityTemplateSwapRight, expandedCellCopyMode, expandedCellCopySaving, showExceptionRange, setShowExceptionRange, customWeekRangeStart, setCustomWeekRangeStart, customWeekRangeEnd, setCustomWeekRangeEnd, setQuadReview, setManualQuadPoints, setFaxRotation, pdfError, busy, setSelectedDocumentId, error, ocrRunMode, setOcrRunMode, llmProvider, setLlmProvider, llmPromptPreset, setLlmPromptPreset, llmModelMode, setLlmModelMode, llmCustomModel, setLlmCustomModel, ocrPrompt, setOcrPrompt, documentVersionOptions, effectiveSelectedDocumentId, effectiveFaxRotation, workingInputGenerationRef, pdfUrl, navigation, confirmWorkflowReplacement, beginWorkflowEditorEdit, selectedWeekValue, contextSuggestion, contextFacilityResolution, contextReady, workflowContextConfirmed, ocrPrerequisiteBlockers, selectedFacility, workflowFacilityLabel, contextFacilityLabel, facilityTemplateMissing, facilityTemplateDirty, facilityTemplateQuantitySummary, facilityTemplateColumnsUnresolved, facilityTemplateReadyForOcr, applyWeekValue, applyCanonicalFacilityContext, applyContextSuggestion, loadFaxHistoryPage, confirmContext, applySelectedFacilityTemplateColumnSwap, appendFacilityTemplateColumn, saveFacilityTemplateColumns, updateExpandedCellCopyMode, applyCustomWeekRange, runOcr, resetOcrSelection, restoreOcrSelection, selectedFaxVersionLabel } = controller;
  return (<section className="panel">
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
                      <FacilityTemplateEditor
          facilityTemplateColumnDraft={controller.facilityTemplateColumnDraft}
          updateFacilityTemplateColumn={controller.updateFacilityTemplateColumn}
          applyFacilityTemplateColumnSwap={controller.applyFacilityTemplateColumnSwap}
          deleteFacilityTemplateColumn={controller.deleteFacilityTemplateColumn} />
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
          <OriginalPdfPanel
            pdfError={controller.pdfError}
            pdfUrl={controller.pdfUrl}
          />
        </section>);
}
