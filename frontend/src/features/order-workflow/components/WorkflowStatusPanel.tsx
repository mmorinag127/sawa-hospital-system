import { FaxTemplateReview } from "./FaxTemplateReview";
import { Button, Checkbox, Dialog, DialogActions, DialogContent, DialogTitle, Input, NativeSelect, TextField } from "@mui/material";
import { JobStatus, sawaTheme } from "@sawa/ui";
import {
  deriveWeekValueFromCalendarRange,
  formatWeekLabel,
  isConcreteWeekValue,
  normalizeConcreteWeekValue,
  normalizeWeekValue,
} from "../../../features/orders/orderDetailUtils";
import Link from "next/link";
import { recognitionReviewReason } from "../constants";
import { formatApiError, formatOcrProgress, weekValueFromRange, formatElapsedSeconds, formatDateTime } from "../helpers/formatting";
import type { WorkflowPanelProps } from "../types";
import { OcrResetDialog } from "./OcrResetDialog";
import { RecognitionReviewDialog } from "./RecognitionReviewDialog";

export function WorkflowStatusPanel({ controller }: WorkflowPanelProps<"workflowStatusPanel">) {
  const { orderId, workflow, ocrResults, inspection, setVisibleStep, busy, setError, selectedOcr, navigation, workflowBlockers, commonJobStatus, quantityContentEditable, ocrJobErrorMessage, ocrJobRecoveryAction, geometryReviewStep, geometryReviewPending, recognitionReviewPending, currentStateLabel, canReviewQuad, workflowFacilityLabel, refreshAll, loadOcrResultDetail, openRecognitionResume, currentFaxVersion, faxVersionLabel } = controller;
  const {faxReviewPending, workflowInputReady, sheetDirty, sheetConflict, effectiveSelectedDocumentId} = controller;
  return (<section className="panel state-panel">
        <div className="state-panel-main">
          <div className="order-identity">
            <strong>{workflowFacilityLabel}</strong>
            <span>{formatWeekLabel(weekValueFromRange(workflow?.week_start, workflow?.week_end)) || "週未設定"}</span>
            <span>{orderId}</span>
          </div>
          {faxReviewPending && <h2>{currentStateLabel}</h2>}
          {faxReviewPending && workflow ? (
            <FaxTemplateReview key={JSON.stringify([orderId,workflow.revision,workflow.ocr_job?.fax_template_proposal?.digest])}
              workflow={workflow} refresh={() => refreshAll()}
              disabled={Boolean(busy || sheetDirty || sheetConflict || !workflowInputReady ||
                !effectiveSelectedDocumentId || workflow.ocr_job?.selected_document_id !== effectiveSelectedDocumentId)} />
          ) : null}
          {workflow?.recognition_override_invalidation ? <p role="status">
            {({quad: "4点", header_axis: "ヘッダー", row_axis: "行・日境界"} as Record<string, string>)[workflow.recognition_override_invalidation.geometry_kind] ?? "幾何"}補正が変更されたため、以前のセル手入力は履歴に保持し、新しいセルには適用しません。保存済みシートは保持しています。
          </p> : null}
          {!faxReviewPending && workflow?.state === "ocr_failed" ? <div role={geometryReviewPending ? "status" : "alert"}>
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
          <OcrResetDialog
          orderId={controller.orderId}
          ocrResetPrompt={controller.ocrResetPrompt}
          setOcrResetPrompt={controller.setOcrResetPrompt}
          busy={controller.busy}
          confirmOcrReset={controller.confirmOcrReset} />
          <RecognitionReviewDialog
          recognitionReview={controller.recognitionReview}
          recognitionValues={controller.recognitionValues}
          setRecognitionValues={controller.setRecognitionValues}
          recognitionReviewMode={controller.recognitionReviewMode}
          busy={controller.busy}
          setError={controller.setError}
          capturePageOwner={controller.capturePageOwner}
          ownsPageInput={controller.ownsPageInput}
          recognitionReviewOwnerRef={controller.recognitionReviewOwnerRef}
          saveRecognitionReview={controller.saveRecognitionReview}
          acceptRecognitionReview={controller.acceptRecognitionReview}
          recognitionDisplayCells={controller.recognitionDisplayCells}
          canEditRecognitionReview={controller.canEditRecognitionReview}
          beginRecognitionEdit={controller.beginRecognitionEdit}
          closeRecognitionReview={controller.closeRecognitionReview} />
          {selectedOcr?.selectable === true && selectedOcr.recognition_acceptance ? <p>読み取り結果は利用者確認済みです。以下は認識実行時のジョブ履歴です。</p> : null}
          {quantityContentEditable && !workflow?.saved_sheet_id ? <Button className="btn ghost workflow-ordinary-control" disabled={Boolean(busy)} onClick={() => setVisibleStep(workflow?.selected_ocr_result_id ? 3 : 2)}>注文確認を開く</Button> : null}
          {workflow?.state === "ocr_running" ? (
            <p className="ocr-progress-inline">OCR進捗: {formatOcrProgress(workflow)}</p>
          ) : null}
        </div>
        <details className="work-details order-info">
          <summary>注文の詳細・履歴</summary>
          <p>{currentStateLabel}</p>
          {!faxReviewPending && <p>{workflow?.headline}</p>}
          {commonJobStatus ? faxReviewPending || recognitionReviewPending || quantityContentEditable || geometryReviewPending ? <details><summary>認識ジョブの履歴</summary><JobStatus job={commonJobStatus} showDetails /></details> : <JobStatus job={commonJobStatus} showDetails /> : <span>ジョブ記録未取得</span>}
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
            <p className="summary-value">{inspection?.ocr_result_count ?? ocrResults.length}件 / {faxReviewPending ? "見出し確認待ち" : quantityContentEditable ? "読み取り完了" : recognitionReviewPending ? "読み取り結果の確認待ち" : formatOcrProgress(workflow)}</p>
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
        </details>
      </section>);
}
