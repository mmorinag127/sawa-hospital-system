import { Button, Checkbox, Dialog, DialogActions, DialogContent, DialogTitle, Input, NativeSelect, TextField } from "@mui/material";
import type { WorkflowV2, OrderVersion, OrderDetail, PreSaveChecks, PreSaveStatus, QuadReviewPayload, HeaderAxisReviewPayload, RecognitionReviewPayload, RowAxisReviewPayload, FacilitySuggestionCandidate, ContextSuggestion, OcrResult, InspectionPayload, SheetPayload, OcrNumericCellItem, SheetAutoEditPatch, SheetAutoEditResult, SheetAnomalyWarning, TargetCellMapItem, OverlayBox, ConfidenceDisplayMode, Step3LayoutMode, OcrPreviewMode, OcrRunMode, OutputPreviewType, OutputPreview, LlmPromptPreset, FacilityOption, FacilityTemplateStatus, ExpandedCellCopyMode, FacilityTemplateColumn, WeekOption, WorkflowRevisionToken } from "../../../features/orders/workflowTypes";
import { formatAiStatus } from "../helpers/formatting";
import { formatAnomalySeverity, anomalyContextValue, formatAnomalyBasis } from "../helpers/anomaly";
import type { OrderWorkflowController } from "../types";


export function SheetReviewTools({ sheetPayload, busy, message, error, ocrConfidenceDisplayMode, setOcrConfidenceDisplayMode, sheetAutoEditResult, selectedAutoEditIndex, selectedAnomalyIndex, columnFillTarget, setColumnFillTarget, columnFillValue, setColumnFillValue, swapLeftColumn, setSwapLeftColumn, swapRightColumn, setSwapRightColumn, quantityColumnOptions, anomalyReview, anomalyWarnings, ocrOverlayItemMap, selectAnomalyWarning, selectAutoEditPatch, fillQuantityColumn, swapQuantityColumns, applyVisibleOcrSuggestions, applySingleSheetAutoEditPatch, dismissSingleSheetAutoEditPatch, applySingleAnomalyCorrection, dismissSingleAnomalyWarning }: Pick<OrderWorkflowController,
  "sheetPayload" | "busy" | "message" | "error" | "ocrConfidenceDisplayMode" | "setOcrConfidenceDisplayMode" | "sheetAutoEditResult" | "selectedAutoEditIndex" | "selectedAnomalyIndex" | "columnFillTarget" | "setColumnFillTarget" | "columnFillValue" | "setColumnFillValue" | "swapLeftColumn" | "setSwapLeftColumn" | "swapRightColumn" | "setSwapRightColumn" | "quantityColumnOptions" | "anomalyReview" | "anomalyWarnings" | "ocrOverlayItemMap" | "selectAnomalyWarning" | "selectAutoEditPatch" | "fillQuantityColumn" | "swapQuantityColumns" | "applyVisibleOcrSuggestions" | "applySingleSheetAutoEditPatch" | "dismissSingleSheetAutoEditPatch" | "applySingleAnomalyCorrection" | "dismissSingleAnomalyWarning">) {
  if (!sheetPayload) return null;
  return (<div className="sheet-toolbar">
                  <details className="work-details"><summary>列の一括編集・読み取り設定</summary>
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
                  </details>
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
                </div>);
}
