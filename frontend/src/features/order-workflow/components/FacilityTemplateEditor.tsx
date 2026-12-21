import { Button, Checkbox, Dialog, DialogActions, DialogContent, DialogTitle, Input, NativeSelect, TextField } from "@mui/material";
import { columnRoleOptions } from "../constants";
import { isQuantityRole } from "../helpers/facilityTemplate";
import type { OrderWorkflowController } from "../types";


export function FacilityTemplateEditor({ facilityTemplateColumnDraft, updateFacilityTemplateColumn, applyFacilityTemplateColumnSwap, deleteFacilityTemplateColumn }: Pick<OrderWorkflowController,
  "facilityTemplateColumnDraft" | "updateFacilityTemplateColumn" | "applyFacilityTemplateColumnSwap" | "deleteFacilityTemplateColumn">) {
  return (<table className="facility-template-table">
                        <thead>
                          <tr>
                            <th>#</th>
                            <th>役割</th>
                            <th>表示名</th>
                            <th>上段ヘッダー</th>
                            <th>操作</th>
                          </tr>
                        </thead>
                        <tbody>
                          {facilityTemplateColumnDraft.map((column, idx) => {
                            return (
                              <tr key={`facility-template-column-${column.index}-${idx}`}>
                                <td>{idx + 1}</td>
                                <td>
                                  <NativeSelect disableUnderline
                                    className="input workflow-ordinary-control"
                                    value={column.role}
                                    onChange={(event) => updateFacilityTemplateColumn(idx, "role", event.target.value)}
                                  >
                                    {columnRoleOptions.map((option) => (
                                      <option key={option.value} value={option.value}>{option.label}</option>
                                    ))}
                                  </NativeSelect>
                                </td>
                                <td>
                                  <Input disableUnderline
                                    className="input workflow-ordinary-control"
                                    value={column.header || ""}
                                    onChange={(event) => updateFacilityTemplateColumn(idx, "header", event.target.value)}
                                    placeholder="表示名"
                                  />
                                </td>
                                <td>
                                  <Input disableUnderline
                                    className="input workflow-ordinary-control"
                                    value={column.header_group || ""}
                                    onChange={(event) => updateFacilityTemplateColumn(idx, "header_group", event.target.value)}
                                    placeholder="空欄なら1段"
                                    disabled={!isQuantityRole(column.role)}
                                  />
                                </td>
                                <td>
                                  <div className="facility-template-row-actions">
                                    <Button className="btn ghost workflow-ordinary-control" type="button" onClick={() => applyFacilityTemplateColumnSwap(idx, idx - 1)} disabled={idx <= 0}>
                                      前へ
                                    </Button>
                                    <Button className="btn ghost workflow-ordinary-control" type="button" onClick={() => applyFacilityTemplateColumnSwap(idx, idx + 1)} disabled={idx >= facilityTemplateColumnDraft.length - 1}>
                                      次へ
                                    </Button>
                                    <Button className="btn danger workflow-ordinary-control" type="button" onClick={() => deleteFacilityTemplateColumn(idx)}>
                                      削除
                                    </Button>
                                  </div>
                                </td>
                              </tr>
                            );
                          })}
                        </tbody>
                      </table>);
}
