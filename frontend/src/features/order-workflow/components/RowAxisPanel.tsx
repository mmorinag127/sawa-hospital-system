import { Button, Checkbox, Dialog, DialogActions, DialogContent, DialogTitle, Input, NativeSelect, TextField } from "@mui/material";

import type { OrderWorkflowController } from "../types";


export function RowAxisPanel({ setVisibleStep, rowAxisLoading, rowAxisMessage, setRowAxisMessage, rowAxisYs, rowDayBoundaries, setRowDayBoundaries, setDraggingRowAxisIndex, selectedRowAxisIndex, setSelectedRowAxisIndex, rowAxisAddMode, setRowAxisAddMode, busy, message, rowAxisReview, beginWorkflowEditorEdit, loadRowAxisReview, saveRowAxisAndRerun, deleteSelectedRowAxis, resetRowAxisYs, handleRowAxisPointerMove, handleRowAxisCanvasClick, rowAxisImageSrc, rowAxisImageWidth, rowAxisImageHeight, rowAxisWarning }: Pick<OrderWorkflowController,
  "setVisibleStep" | "rowAxisLoading" | "rowAxisMessage" | "setRowAxisMessage" | "rowAxisYs" | "rowDayBoundaries" | "setRowDayBoundaries" | "setDraggingRowAxisIndex" | "selectedRowAxisIndex" | "setSelectedRowAxisIndex" | "rowAxisAddMode" | "setRowAxisAddMode" | "busy" | "message" | "rowAxisReview" | "beginWorkflowEditorEdit" | "loadRowAxisReview" | "saveRowAxisAndRerun" | "deleteSelectedRowAxis" | "resetRowAxisYs" | "handleRowAxisPointerMove" | "handleRowAxisCanvasClick" | "rowAxisImageSrc" | "rowAxisImageWidth" | "rowAxisImageHeight" | "rowAxisWarning">) {
  const days = rowAxisReview?.calendar_days ?? [];
  const headerBands = rowAxisReview?.header_band_count ?? 0;
  const firstMissing = days.findIndex((_, index) => !rowDayBoundaries[index]);
  const firstMismatch = days.findIndex((day, i) =>
    day.expected_band_count != null && rowDayBoundaries[i] && rowDayBoundaries[i + 1] &&
    Number(rowDayBoundaries[i + 1]) - Number(rowDayBoundaries[i]) !== day.expected_band_count);
  return (<section className="panel row-axis-review-panel">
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
          {rowAxisReview?.error_detail === "fax_body_header_boundary_unresolved" && (
            <div className="row-actions">
              <Button disabled={Boolean(busy)} onClick={() => setVisibleStep(1.6)}>STEP1.6で数量欄の縦線を確認</Button>
              {rowAxisYs.length > headerBands + 1 && <Button disabled={Boolean(busy)}
                onClick={() => setSelectedRowAxisIndex(headerBands)}>最初の献立行の上端候補を強調</Button>}
            </div>
          )}
          {days.length > 0 && !rowAxisLoading && !rowAxisReview?.prerequisite_action && (
            <p role="status">{firstMissing >= 0
              ? `${days[firstMissing].date} の最初の行を原本で確認し、下の選択欄で指定してください。`
              : !rowDayBoundaries.at(-1) ? "最終日の下端を原本の最下線に合わせてください。"
              : firstMismatch >= 0 ? `${days[firstMismatch].date} の献立は${days[firstMismatch].expected_band_count}行です。この日の開始位置と次の区切りを確認してください。`
              : "原本と各日の区切りを照合してから「行推定補正を保存してOCR再実行」を押してください。"}</p>
          )}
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
            {rowAxisLoading ? "原本の横線を取得中です。" : `現在 ${rowAxisYs.length} 本。横線はドラッグで移動できます。追加する場合は「行境界を追加」を押して原本の横線をクリックしてください。`}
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
        </section>);
}
