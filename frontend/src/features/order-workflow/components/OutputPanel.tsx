import { Button, Checkbox, Dialog, DialogActions, DialogContent, DialogTitle, Input, NativeSelect, TextField } from "@mui/material";
import { normalizeDietLabel, formatWorkflowQuantity, formatWorkflowBagType, extractWorkflowBagRows, buildWorkflowBagSummaryRows, groupWorkflowBagRowsByDate, formatOutputPreviewCell } from "../../../features/orders/workflowBagView";
import { formatDateTime } from "../helpers/formatting";
import type { WorkflowPanelProps } from "../types";
import { BaggingTable } from "./BaggingTable";

export function OutputPanel({ controller }: WorkflowPanelProps<"outputPanel">) {
  const { orderId, workflow, inspection, displayLoading, displayReadyRef, busy, quantityOutputBlocked, downloadMessage, outputPreview, outputPreviewMessage, outputPreviewLoading, menuAmountUnresolved, bagRows, bagSummaryGroups, pendingQuantityKeys, jumpToQuantityReview, runBagging, finalConfirm, openOutput, openHtmlOutput, outputPreviewLabels, loadOutputPreview } = controller;
  const needsQuantity = Boolean(pendingQuantityKeys.size || quantityOutputBlocked);
  const confirmed = workflow?.state === "confirmed";
  const hasOutput = Boolean(workflow?.output_bundle_id);
  const blocked = !confirmed && (!workflow?.saved_sheet_id || needsQuantity || menuAmountUnresolved);
  const prompt = confirmed ? "注文を確定しました" : needsQuantity ? "未確定の数量を確認してください"
    : !workflow?.saved_sheet_id ? "先に注文シートを保存してください"
    : menuAmountUnresolved ? "不足している献立の分量を登録してください"
    : hasOutput ? "帳票を確認し、注文を確定してください" : "保存した注文から帳票を作成してください";
  const create = (<Button className="btn primary workflow-ordinary-control" type="button" onClick={runBagging} disabled={Boolean(busy || displayLoading || displayReadyRef.current !== "output" || menuAmountUnresolved || pendingQuantityKeys.size || !workflow?.saved_sheet_id)}>
                出力確認を作成
              </Button>);
  const finish = (<Button className="btn primary workflow-ordinary-control" type="button" onClick={finalConfirm} disabled={Boolean(busy || displayLoading || displayReadyRef.current !== "output" || (workflow?.state !== "confirmed" && (menuAmountUnresolved || pendingQuantityKeys.size || !workflow?.output_bundle_id)))}>
                {workflow?.state === "confirmed" ? "一覧にもどる" : "確定して一覧にもどる"}
              </Button>);
  return (<section className="panel">
          <h2 className="task-caption">確定・出力</h2>
          <header className="panel-header">
            <div><strong className="task-prompt">{prompt}</strong></div>
            <div className="row-actions">
              {blocked ?
                (!workflow?.saved_sheet_id && !needsQuantity ? <Button onClick={() => controller.setVisibleStep(workflow?.selected_ocr_result_id ? 3 : 2)}>注文確認へ戻る</Button> : null)
                : hasOutput || confirmed ? finish : create}
              <details className="work-details"><summary>その他の出力操作</summary>
                {blocked ? <>{create}{finish}</> : hasOutput || confirmed ? create : finish}
              </details>
            </div>
          </header>
          {pendingQuantityKeys.size || quantityOutputBlocked ? <div role="status" className="notice warning">
            {pendingQuantityKeys.size ? `未確定の数量 ${pendingQuantityKeys.size}件` : "保存済みシートに要確認の数量があります。"}
            <Button type="button" onClick={jumpToQuantityReview}>最初の要確認セルへ</Button>
          </div> : null}
          {displayLoading ? <p role="status">保存出力を取得中...</p> : null}
          {inspection?.bagging_result ? (
            <div className="result-summary">
              <details className="work-details"><summary>袋分け結果（{bagRows.length}袋）</summary>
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
                        <BaggingTable group={group} />
                      </div>
                    </div>
                  ))}
                </div>
              ) : (
                <p className="subtle">数量行がありません。</p>
              )}
              </details>
            </div>
          ) : null}
          {inspection?.output_bundle ? (
            <div className="result-summary">
              <details className="work-details"><summary>出力日時・管理情報</summary>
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
              </details>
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
          ) : null}
        </section>);
}
