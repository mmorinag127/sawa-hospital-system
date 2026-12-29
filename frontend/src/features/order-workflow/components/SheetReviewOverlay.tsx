import { useEffect } from "react";
import { FaxNotes } from "./FaxNotes";
import { Button, Checkbox, Dialog, DialogActions, DialogContent, DialogTitle, Input, NativeSelect, TextField } from "@mui/material";

import type { OrderWorkflowController } from "../types";

type Props = Pick<OrderWorkflowController, "pdfError" | "ocrPreviewMode" | "setOcrPreviewMode" | "focusedSheetCell" | "setOverlayImageSize" | "overlayImageRef" | "selectedOcr" | "step3PreviewImageUrl" | "step3PreviewPdfUrl" | "canRenderSheetReviewValues" | "sheetReviewItems" | "focusedTargetBox" | "focusedRowBox" | "focusedColumnBox">;

export function SheetReviewOverlay({ pdfError, ocrPreviewMode, setOcrPreviewMode, focusedSheetCell, setOverlayImageSize, overlayImageRef, selectedOcr, step3PreviewImageUrl, step3PreviewPdfUrl, canRenderSheetReviewValues, sheetReviewItems, focusedTargetBox, focusedRowBox, focusedColumnBox }: Props) {
  useEffect(() => {
    const image = overlayImageRef.current;
    if (!image || typeof ResizeObserver === "undefined") return;
    const observer = new ResizeObserver(() => {
      if (image.naturalWidth) setOverlayImageSize({
        naturalWidth: image.naturalWidth, naturalHeight: image.naturalHeight,
        width: image.clientWidth, height: image.clientHeight,
      });
    });
    observer.observe(image);
    return () => observer.disconnect();
  }, [overlayImageRef, setOverlayImageSize, step3PreviewImageUrl, step3PreviewPdfUrl, ocrPreviewMode]);
  return (<div className="step3-overlay-pane">
                <div className="preview-header">
                  <div>
                    <span className="field-label">
                      {ocrPreviewMode === "sheet" ? "シート確認" : ocrPreviewMode === "overlay" ? "読み取り結果" : "原本PDF"}
                    </span>
                  </div>
                  <div className="preview-header-actions">
                    <div className="preview-mode-toggle" aria-label="注文確認の原本表示">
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
                        シート表示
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
                      <FaxNotes key={selectedOcr?.ocr_result_id} notes={ocrPreviewMode === "overlay" ? selectedOcr?.fax_notes : undefined}><img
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
                      /></FaxNotes>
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
              </div>);
}
