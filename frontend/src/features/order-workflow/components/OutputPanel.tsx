import { Button, Checkbox, Dialog, DialogActions, DialogContent, DialogTitle, Input, NativeSelect, TextField } from "@mui/material";
import { normalizeDietLabel, formatWorkflowQuantity, formatWorkflowBagType, extractWorkflowBagRows, buildWorkflowBagSummaryRows, groupWorkflowBagRowsByDate, formatOutputPreviewCell } from "../../../features/orders/workflowBagView";
import { formatDateTime } from "../helpers/formatting";
import type { WorkflowPanelProps } from "../types";
import { BaggingTable } from "./BaggingTable";

export function OutputPanel({ controller }: WorkflowPanelProps) {
  const { orderId, workflow, inspection, displayLoading, displayReadyRef, busy, quantityOutputBlocked, downloadMessage, outputPreview, outputPreviewMessage, outputPreviewLoading, menuAmountUnresolved, bagRows, bagSummaryGroups, pendingQuantityKeys, jumpToQuantityReview, runBagging, finalConfirm, openOutput, openHtmlOutput, outputPreviewLabels, loadOutputPreview } = controller;
  return (<section className="panel">
          <p className="step-tag">Step4</p>
          <header className="panel-header">
            <div>
              <h2>出力確認</h2>
              <p className="subtle">袋分け、ラベル、納品書、総量をまとめて確認して、問題なければ注文を確定します。</p>
            </div>
            <div className="row-actions">
              <Button className="btn primary workflow-ordinary-control" type="button" onClick={runBagging} disabled={Boolean(busy || displayLoading || displayReadyRef.current !== "output" || menuAmountUnresolved || pendingQuantityKeys.size || !workflow?.saved_sheet_id)}>
                出力確認を作成
              </Button>
              <Button className="btn primary workflow-ordinary-control" type="button" onClick={finalConfirm} disabled={Boolean(busy || displayLoading || displayReadyRef.current !== "output" || (workflow?.state !== "confirmed" && (menuAmountUnresolved || pendingQuantityKeys.size || !workflow?.output_bundle_id)))}>
                {workflow?.state === "confirmed" ? "一覧にもどる" : "確定して一覧にもどる"}
              </Button>
            </div>
          </header>
          {pendingQuantityKeys.size || quantityOutputBlocked ? <div role="status" className="notice warning">
            {pendingQuantityKeys.size ? `未確定の数量 ${pendingQuantityKeys.size}件` : "保存済みシートに要確認の数量があります。"}
            <Button type="button" onClick={jumpToQuantityReview}>最初の要確認セルへ</Button>
          </div> : null}
          {displayLoading ? <p role="status">保存出力を取得中...</p> : null}
          {inspection?.bagging_result ? (
            <div className="result-summary">
              <h3>袋分け結果</h3>
              <div className="summary-grid summary-grid--compact">
                <div className="summary-primary-card">
                  <span className="field-label">対象行</span>
                  <p className="summary-value">{Number((inspection.bagging_result.summary as any)?.line_count || 0)}件</p>
                </div>
                <div className="summary-primary-card">
                  <span className="field-label">数量行</span>
                  <p className="summary-value">{Number((inspection.bagging_result.summary as any)?.quantity_line_count || 0)}件</p>
                </div>
                <div className="summary-primary-card">
                  <span className="field-label">合計数量</span>
                  <p className="summary-value">{formatWorkflowQuantity((inspection.bagging_result.summary as any)?.total_quantity)}</p>
                </div>
                <div className="summary-primary-card">
                  <span className="field-label">袋数</span>
                  <p className="summary-value">{bagRows.length}袋</p>
                </div>
              </div>
              {bagSummaryGroups.length ? (
                <div className="wrap-grid workflow-bag-groups">
                  <p className="bag-summary-note subtle">
                    同じ日付の数量セルをまとめて表示します。区分・メニュー・食種・エリアを確認してから確定してください。
                  </p>
                  {bagSummaryGroups.map((group) => (
                    <div key={`workflow-bag-${group.date}`} className="date-group">
                      <div className="date-group-header">
                        <span className="date-group-title">{group.date}</span>
                        <span className="group-count">{group.rows.length}件</span>
                      </div>
                      <div className="table-wrap">
                        <BaggingTable controller={controller} group={group} />
                      </div>
                    </div>
                  ))}
                </div>
              ) : (
                <p className="subtle">数量行がありません。</p>
              )}
            </div>
          ) : (
            <div className="empty-result-panel">
              <p className="subtle">出力確認はまだ作成されていません。保存済みシートから出力確認を作成してください。</p>
            </div>
          )}
          {inspection?.output_bundle ? (
            <div className="result-summary">
              <h3>出力</h3>
              <div className="summary-grid summary-grid--compact">
                <div className="summary-primary-card">
                  <span className="field-label">出力状態</span>
                  <p className="summary-value">{String(inspection.output_bundle.status || "-")}</p>
                </div>
                <div className="summary-primary-card">
                  <span className="field-label">出力ID</span>
                  <p className="summary-value">{String(inspection.output_bundle.output_bundle_id || "-")}</p>
                </div>
                <div className="summary-primary-card">
                  <span className="field-label">作成日時</span>
                  <p className="summary-value">{formatDateTime(String(inspection.output_bundle.created_at || ""))}</p>
                </div>
              </div>
              <div className="outputs">
                <div className="output-card">
                  <span className="output-link">ラベルCSV</span>
                  <Button className="btn primary workflow-ordinary-control" type="button" onClick={() => openOutput(`/outputs/labels?order_id=${orderId}`, "ラベルCSV")}>
                    ダウンロード
                  </Button>
                  <Button className="btn ghost workflow-ordinary-control" type="button" onClick={() => loadOutputPreview("labels")} disabled={outputPreviewLoading}>
                    プレビュー
                  </Button>
                </div>
                <div className="output-card">
                  <span className="output-link">納品書HTML</span>
                  <Button className="btn primary workflow-ordinary-control" type="button" onClick={() => openHtmlOutput(`/outputs/delivery-notes/html?order_id=${orderId}`, "納品書HTML")}>
                    開く
                  </Button>
                  <Button className="btn ghost workflow-ordinary-control" type="button" onClick={() => loadOutputPreview("delivery")} disabled={outputPreviewLoading}>
                    プレビュー
                  </Button>
                </div>
                <div className="output-card">
                  <span className="output-link">FAX読取シートExcel</span>
                  <Button className="btn primary workflow-ordinary-control" type="button" onClick={() => openOutput(`/outputs/order-form-saved-sheet?order_id=${orderId}`, "FAX読取シートExcel")}>
                    ダウンロード
                  </Button>
                  <Button className="btn ghost workflow-ordinary-control" type="button" onClick={() => loadOutputPreview("order_form_saved_sheet")} disabled={outputPreviewLoading}>
                    プレビュー
                  </Button>
                </div>
                <div className="output-card">
                  <span className="output-link">総量CSV</span>
                  <Button className="btn primary workflow-ordinary-control" type="button" onClick={() => openOutput(`/outputs/manufacturing-aggregate?order_id=${orderId}`, "総量CSV")}>
                    ダウンロード
                  </Button>
                  <Button className="btn ghost workflow-ordinary-control" type="button" onClick={() => loadOutputPreview("aggregate")} disabled={outputPreviewLoading}>
                    プレビュー
                  </Button>
                </div>
              </div>
              {downloadMessage ? <p className="subtle">{downloadMessage}</p> : null}
              {outputPreviewMessage ? <p className="subtle">{outputPreviewMessage}</p> : null}
              {outputPreview ? (
                <details className="output-preview" open>
                  <summary>
                    プレビュー: {outputPreviewLabels[outputPreview.type]}
                    {outputPreview.rows.length ? ` (${outputPreview.rows.length}件)` : ""}
                  </summary>
                  <div className="table-wrap">
                    <table>
                      {outputPreview.headers.length ? (
                        <thead>
                          <tr>
                            {outputPreview.headers.map((header, idx) => (
                              <th key={`preview-head-${idx}`}>{header}</th>
                            ))}
                          </tr>
                        </thead>
                      ) : null}
                      <tbody>
                        {outputPreview.rows.map((row, rowIdx) => (
                          <tr key={`preview-row-${rowIdx}`}>
                            {row.map((cell, idx) => (
                              <td key={`preview-cell-${rowIdx}-${idx}`}>
                                {formatOutputPreviewCell(cell, outputPreview.headers[idx])}
                              </td>
                            ))}
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  </div>
                </details>
              ) : null}
            </div>
          ) : (
            <div className="empty-result-panel">
              <p className="subtle">出力確認はまだ作成されていません。保存済みシートから出力確認を作成してください。</p>
            </div>
          )}
        </section>);
}
