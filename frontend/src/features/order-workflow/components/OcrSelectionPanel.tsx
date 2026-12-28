import { FaxNotes } from "./FaxNotes";
import { Button, Checkbox, Dialog, DialogActions, DialogContent, DialogTitle, Input, NativeSelect, TextField } from "@mui/material";
import { formatDateTime, formatApiError } from "../helpers/formatting";
import { recognitionReviewReason } from "../constants";
import type { OrderWorkflowController } from "../types";


export function OcrSelectionPanel({ ocrResults, ocrHistoryBeforeId, ocrHistoryLoading, setVisibleStep, displayLoading, displayReadyRef, pdfError, busy, setError, ocrPreviewMode, setOcrPreviewMode, selectedOcr, pdfUrl, canReviewQuad, loadOcrHistoryPage, loadOcrResultDetail, openRecognitionResume, loadRecognitionAcceptance, selectOcr, deleteOcr }: Pick<OrderWorkflowController,
  "ocrResults" | "ocrHistoryBeforeId" | "ocrHistoryLoading" | "setVisibleStep" | "displayLoading" | "displayReadyRef" | "pdfError" | "busy" | "setError" | "ocrPreviewMode" | "setOcrPreviewMode" | "selectedOcr" | "pdfUrl" | "canReviewQuad" | "loadOcrHistoryPage" | "loadOcrResultDetail" | "openRecognitionResume" | "loadRecognitionAcceptance" | "selectOcr" | "deleteOcr">) {
  return (<section className="panel">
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
                        <FaxNotes compact key={item.ocr_result_id} notes={item.fax_notes}><img className="ocr-overlay-preview-image" src={item.overlay_url} alt={`${item.ocr_result_id} overlay`} /></FaxNotes>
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
        </section>);
}
