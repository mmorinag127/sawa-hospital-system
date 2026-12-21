import { Button, Checkbox, Dialog, DialogActions, DialogContent, DialogTitle, Input, NativeSelect, TextField } from "@mui/material";

import type { OrderWorkflowController } from "../types";


export function QuadReviewPanel({ quadReviewLoading, quadReviewMessage, manualQuadMode, setManualQuadMode, manualQuadPoints, setManualQuadPoints, busy, quadReview, beginWorkflowEditorEdit, loadQuadReview, saveQuadAndRerun, handleQuadImageClick, quadImageSrc, quadImageWidth, quadImageHeight, suggestedQuad, activeQuad, quadPolylinePoints }: Pick<OrderWorkflowController,
  "quadReviewLoading" | "quadReviewMessage" | "manualQuadMode" | "setManualQuadMode" | "manualQuadPoints" | "setManualQuadPoints" | "busy" | "quadReview" | "beginWorkflowEditorEdit" | "loadQuadReview" | "saveQuadAndRerun" | "handleQuadImageClick" | "quadImageSrc" | "quadImageWidth" | "quadImageHeight" | "suggestedQuad" | "activeQuad" | "quadPolylinePoints">) {
  return (<section className="panel quad-review-panel">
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
        </section>);
}
