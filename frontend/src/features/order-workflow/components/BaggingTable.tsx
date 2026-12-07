import { normalizeDietLabel, formatWorkflowQuantity, formatWorkflowBagType, extractWorkflowBagRows, buildWorkflowBagSummaryRows, groupWorkflowBagRowsByDate, formatOutputPreviewCell } from "../../../features/orders/workflowBagView";

import type { OrderWorkflowController, WorkflowPanelProps } from "../types";


export function BaggingTable({ controller, group }: WorkflowPanelProps & { group: OrderWorkflowController["bagSummaryGroups"][number] }) {
  const {  } = controller;
  return (<table className="bag-summary-table">
                          <thead>
                            <tr>
                              <th>食区</th>
                              <th>メニュー</th>
                              <th>区分</th>
                              <th>エリア</th>
                              <th>袋種</th>
                              <th>注文数</th>
                              <th>計算結果</th>
                            </tr>
                          </thead>
                          <tbody>
                            {group.rows.map((bag) => (
                              <tr key={`${group.date}-${bag.id}`}>
                                <td>{bag.daypart || "-"}</td>
                                <td>{bag.menu_name || "-"}</td>
                                <td>{normalizeDietLabel(bag.diet_type)}</td>
                                <td>{bag.area_id || "-"}</td>
                                <td>{formatWorkflowBagType(bag.bag_type)}</td>
                                <td className="bag-total-qty">{formatWorkflowQuantity(bag.total_quantity)}</td>
                                <td className="bag-calc-result-cell">
                                  <span className={`bag-count-badge${bag.bag_count > 1 ? " split" : ""}`}>
                                    {bag.bag_count}袋
                                  </span>
                                  {bag.bag_count > 1 ? (
                                    <span className="bag-calc-breakdown">{bag.breakdowns.join(" + ")}</span>
                                  ) : null}
                                </td>
                              </tr>
                            ))}
                          </tbody>
                        </table>);
}
