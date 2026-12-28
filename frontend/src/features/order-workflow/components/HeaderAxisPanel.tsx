import { Button, Checkbox, Dialog, DialogActions, DialogContent, DialogTitle, Input, NativeSelect, TextField } from "@mui/material";
import { MIN_HEADER_AXIS_REQUEST_TIMEOUT_MS, MAX_HEADER_AXIS_REQUEST_TIMEOUT_MS } from "../constants";
import type { OrderWorkflowController } from "../types";


export function HeaderAxisPanel({ setVisibleStep, headerAxisLoading, headerAxisMessage, setHeaderAxisMessage, headerAxisXs, setDraggingHeaderAxisIndex, headerAxisTimeoutSeconds, setHeaderAxisTimeoutSeconds, selectedHeaderAxisIndex, setSelectedHeaderAxisIndex, headerAxisAddMode, setHeaderAxisAddMode, busy, message, headerAxisReview, loadHeaderAxisReview, saveHeaderAxisAndRerun, deleteSelectedHeaderAxis, resetHeaderAxisXs, handleHeaderAxisPointerMove, handleHeaderAxisCanvasClick, headerAxisImageSrc, headerAxisImageWidth, headerAxisImageHeight, headerAxisCropX0, headerAxisCropY0, headerAxisDisplayYLevels, headerAxisExpectedCount, headerAxisCountWarning }: Pick<OrderWorkflowController,
  "setVisibleStep" | "headerAxisLoading" | "headerAxisMessage" | "setHeaderAxisMessage" | "headerAxisXs" | "setDraggingHeaderAxisIndex" | "headerAxisTimeoutSeconds" | "setHeaderAxisTimeoutSeconds" | "selectedHeaderAxisIndex" | "setSelectedHeaderAxisIndex" | "headerAxisAddMode" | "setHeaderAxisAddMode" | "busy" | "message" | "headerAxisReview" | "loadHeaderAxisReview" | "saveHeaderAxisAndRerun" | "deleteSelectedHeaderAxis" | "resetHeaderAxisXs" | "handleHeaderAxisPointerMove" | "handleHeaderAxisCanvasClick" | "headerAxisImageSrc" | "headerAxisImageWidth" | "headerAxisImageHeight" | "headerAxisCropX0" | "headerAxisCropY0" | "headerAxisDisplayYLevels" | "headerAxisExpectedCount" | "headerAxisCountWarning">) {
  return (<section className="panel header-axis-review-panel">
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
          {headerAxisReview?.error_detail === "header_x_cluster_count_mismatch" && (
            <Button disabled={Boolean(busy)} onClick={() => setVisibleStep(1)}>STEP1で原本の施設名・対象週と登録内容を照合</Button>
          )}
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
        </section>);
}
