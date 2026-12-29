import { useRef } from "react";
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
  const settings = useRef<HTMLDialogElement>(null);
  const reviewing = Boolean(workflow?.ocr_job?.fax_template_proposal?.source && workflow.state === "ocr_failed");
  const reading = workflow?.state === "ocr_running";
  const configured = workflow?.state !== "not_initialized" && workflowContextConfirmed && contextReady && workflow?.facility_id === contextForm.facility_id
    && selectedWeekValue === weekValueFromRange(workflow.week_start, workflow.week_end);
  const ready = configured && contextFacilityResolution.status === "ready" && facilityTemplateReadyForOcr && !ocrPrerequisiteBlockers.length;
  const existing = ready && !reviewing && !reading && Boolean(workflow?.selected_ocr_result_id || workflow?.completed_fax_result_id)
    && effectiveSelectedDocumentId === workflow?.ocr_job?.selected_document_id;
  const readButton = (
    <Button className="btn primary workflow-ordinary-control" type="button" onClick={() => { settings.current?.close(); void runOcr(); }}
      disabled={Boolean(busy || reading || !ready)}>FAXを読み取る</Button>
  );
  return (<section className="panel">
          <header className="panel-header next-task">
            <div>

              <h2>{reviewing ? "原本と見出しを見比べてください" : reading ? "FAXを読み取っています（OCR処理中）" :
                existing ? "読み取り済みの注文を確認できます" : facilityTemplateMissing ? "施設の帳票を登録してください" :
                !contextReady ? "施設と対象週を選んでください" : !configured ? "施設と対象週を確認して保存してください" :
                !ready ? "読み取り前に設定を確認してください" : "施設と対象週はこれでよろしいですか？"}</h2>
              {reading ? <span role="status">{workflow.ocr_job?.progress_total && workflow.ocr_job.progress_step != null
                ? workflow.ocr_job.progress_step + " / " + workflow.ocr_job.progress_total + "　" : ""}
                完了すると自動でシートに進みます。</span> :
                <div className="confirm-selection"><strong>{contextFacilityLabel}</strong>
                  <span>{formatWeekLabel(selectedWeekValue || "") || "週未選択"}</span></div>}
            </div>
            {pdfUrl ? (
              <a className="ghost-link" href={pdfUrl} target="_blank" rel="noreferrer">
                原本を開く
              </a>
            ) : (
              <span className="subtle">{pdfError || "PDFを読み込み中..."}</span>
            )}
            <div className="next-actions">
              <Button type="button" onClick={() => settings.current?.showModal()}>施設・対象週・FAXを変更</Button>
              {ready && !reviewing && !reading && (existing ? <Button type="button" className="btn primary workflow-ordinary-control"
                onClick={() => controller.setVisibleStep(workflow?.selected_ocr_result_id ? 3 : 2)}>注文確認に戻る</Button> : readButton)}
            </div>
          </header>
          <dialog ref={settings} className="fax-dialog" onCancel={event => { if (busy) event.preventDefault(); }}>
            <header className="panel-header"><h2>受付設定</h2>
              <Button type="button" disabled={Boolean(busy)} onClick={() => settings.current?.close()}>閉じる</Button>
            </header>
          {controller.error && <p role="alert">{controller.error}</p>}
          <details className="work-details fax-settings"
            open>
            <summary>施設と対象週の設定</summary>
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
            <details className="work-details"><summary>登録済みの設定と選択内容</summary>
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
            </details>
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
              <Button className="btn primary workflow-ordinary-control" type="button" onClick={async () => { if (await confirmContext()) settings.current?.close(); }} disabled={Boolean(busy || !contextReady || facilityTemplateMissing)}>
                {facilityTemplateMissing ? "先にテンプレート登録" : contextReady ? "設定を保存" : "施設と週を選択"}
              </Button>
              <details className="work-details"><summary>読取オプション</summary>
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
              <label>
                <input type="checkbox" checked={effectiveFaxRotation === 180}
                  disabled={Boolean(busy || !effectiveSelectedDocumentId || ocrRunMode !== "hakodate")}
                  onChange={(event) => { ++workingInputGenerationRef.current; setFaxRotation(event.target.checked ? 180 : 0); }} />
                FAXを上下反転（180度回転）
              </label>
              </details>
              <details><summary>読取結果の復旧</summary><Button type="button" className="btn ghost workflow-ordinary-control"
                disabled={Boolean(busy) || !workflow?.revision || workflow?.state === "ocr_running"}
                onClick={resetOcrSelection}>OCR選択を解除</Button></details>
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
            {contextForm.facility_id && !facilityTemplateMissing ? (
              <details className="work-details" open={facilityTemplateDirty || facilityTemplateColumnsUnresolved}>
                <summary>施設の列設定</summary>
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
              </details>
            ) : null}
          </div>
          {(!ready || reviewing || reading || existing) && readButton}
          </details>
          </dialog>
          <OriginalPdfPanel
            pdfError={controller.pdfError}
            pdfUrl={controller.pdfUrl}
          />
        </section>);
}
