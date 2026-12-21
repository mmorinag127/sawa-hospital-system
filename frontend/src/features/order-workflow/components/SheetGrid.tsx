import { editableQuantities, isNumericQuantity, isQuantityField, pendingQuantities, quantityReview } from "../../../features/orders/sheetQuantities";
import { sheetWidthClass, isLockedSheetField, stickyLeftForSheetField, sheetRowClassName, confidenceTierVisible } from "../helpers/sheet";
import type { OrderWorkflowController } from "../types";

type Props = Pick<OrderWorkflowController, "sheetPayload" | "busy" | "setOcrPreviewMode" | "setFocusedSheetCell" | "pendingSheetCellEditsRef" | "ocrConfidenceDisplayMode" | "selectedAutoEditIndex" | "selectedAnomalyIndex" | "pendingQuantityKeys" | "anomalyCellMap" | "autoEditCellMap" | "ocrOverlayItemMap" | "flushPendingSheetCellEdits" | "updateSheetCell" | "confirmQuantityBlank" | "handleSheetInputKeyDown">;

export function SheetGrid({ sheetPayload, busy, setOcrPreviewMode, setFocusedSheetCell, pendingSheetCellEditsRef, ocrConfidenceDisplayMode, selectedAutoEditIndex, selectedAnomalyIndex, pendingQuantityKeys, anomalyCellMap, autoEditCellMap, ocrOverlayItemMap, flushPendingSheetCellEdits, updateSheetCell, confirmQuantityBlank, handleSheetInputKeyDown }: Props) {
  if (!sheetPayload) return null;
  return (<table className="sheet-table compact-sheet-table">
                    <thead>
                      <tr>
                        <th className="sheet-row-index-col">#</th>
                        {sheetPayload.header.map((label, colIdx) => (
                          <th
                            key={`${sheetPayload.fields[colIdx] || "col"}-${colIdx}`}
                            className={[
                              sheetWidthClass(sheetPayload.fields[colIdx]),
                              isLockedSheetField(sheetPayload.fields[colIdx]) ? "sticky-structural-col" : "",
                            ].filter(Boolean).join(" ")}
                            style={isLockedSheetField(sheetPayload.fields[colIdx]) ? { left: `${stickyLeftForSheetField(sheetPayload.fields[colIdx], colIdx)}px` } : undefined}
                          >
                            {label || sheetPayload.fields[colIdx]}
                          </th>
                        ))}
                      </tr>
                    </thead>
                    <tbody>
                      {sheetPayload.rows.map((row, rowIdx) => (
                        <tr className={sheetRowClassName(sheetPayload, rowIdx)} key={sheetPayload.row_ids?.[rowIdx] || `row-${rowIdx}`}>
                          <th className="sheet-row-index-col">{rowIdx + 1}</th>
                          {sheetPayload.fields.map((field, colIdx) => {
                            const confidenceTier = String(sheetPayload.cell_confidence_rows?.[rowIdx]?.[colIdx] || "").trim();
                            const belowThreshold = confidenceTier && !confidenceTierVisible(confidenceTier, ocrConfidenceDisplayMode);
                            const overlayItem = !String(row[colIdx] || "").trim() ? ocrOverlayItemMap.get(`${rowIdx}:${colIdx}`) : null;
                            const rawOverlayValue = String(overlayItem?.value || "").trim();
                            const overlayValue = isQuantityField(field) && !isNumericQuantity(rawOverlayValue) ? '' : rawOverlayValue;
                            const autoEditCell = autoEditCellMap.get(`${rowIdx}:${colIdx}`);
                            const autoEditSelected = autoEditCell && selectedAutoEditIndex === autoEditCell.index;
                            const autoEditCurrent = autoEditCell ? String(autoEditCell.patch.current_value ?? row[colIdx] ?? "").trim() : "";
                            const autoEditSuggested = autoEditCell ? String(autoEditCell.patch.suggested_value || "").trim() : "";
                            const anomalyCell = anomalyCellMap.get(`${rowIdx}:${colIdx}`);
                            const anomalySeverity = anomalyCell ? String(anomalyCell.warning.severity || "medium").trim() || "medium" : "";
                            const anomalySelected = anomalyCell && selectedAnomalyIndex === anomalyCell.index;
                            const anomalyCurrent = anomalyCell ? String(anomalyCell.warning.value ?? row[colIdx] ?? "").trim() : "";
                            const anomalySuggested = anomalyCell ? String(anomalyCell.warning.suggested_value || "").trim() : "";
                            if (!sheetPayload) return null;
  return (
                              <td
                                key={`${field}-${colIdx}`}
                                className={[
                                  isLockedSheetField(field) ? "sticky-structural-col" : "",
                                  sheetWidthClass(field),
                                  confidenceTier ? `confidence-${confidenceTier}` : "",
                                  belowThreshold ? "below-confidence-threshold" : "",
                                  overlayValue ? "has-overlay-suggestion" : "",
                                  autoEditCell ? "sheet-auto-edit-candidate" : "",
                                  autoEditSelected ? "sheet-auto-edit-selected" : "",
                                  anomalySeverity ? `sheet-anomaly-${anomalySeverity}` : "",
                                  anomalySelected ? "sheet-anomaly-selected" : "",
                                ].filter(Boolean).join(" ")}
                                style={isLockedSheetField(field) ? { left: `${stickyLeftForSheetField(field, colIdx)}px` } : undefined}
                              >
                                <div className="sheet-input-wrap">
                                  {overlayValue ? <span className="sheet-overlay-suggestion">{overlayValue}</span> : null}
                                  {autoEditSuggested ? (
                                    <span className="sheet-cell-candidate sheet-cell-candidate-ai">
                                      {(autoEditCurrent || "空")}→{autoEditSuggested}
                                    </span>
                                  ) : null}
                                  {anomalySuggested ? (
                                    <span className="sheet-cell-candidate sheet-cell-candidate-anomaly">
                                      {(anomalyCurrent || "空")}→{anomalySuggested}
                                    </span>
                                  ) : null}
                                  <input
                                    key={`${sheetPayload.row_ids?.[rowIdx] || rowIdx}:${field}:${colIdx}:${row[colIdx] || ""}`}
                                    data-sheet-row={rowIdx}
                                    data-sheet-col={colIdx}
                                    defaultValue={pendingSheetCellEditsRef.current.get(`${rowIdx}:${colIdx}`)?.value ?? row[colIdx] ?? ""}
                                    readOnly={isLockedSheetField(field)}
                                    inputMode={isQuantityField(field) ? "decimal" : undefined}
                                    aria-label={pendingQuantityKeys.has(`${rowIdx}:${colIdx}`)
                                      ? `${rowIdx + 1}行目 ${sheetPayload.header[colIdx] || field}の要確認数量` : undefined}
                                    onFocus={() => setFocusedSheetCell({ rowIndex: rowIdx, colIndex: colIdx })}
                                    onBlur={() => {
                                      flushPendingSheetCellEdits();
                                    }}
                                    onKeyDown={(event) => handleSheetInputKeyDown(event, rowIdx, colIdx)}
                                    onChange={(event) => {
                                      const value = event.target.value;
                                      if (isQuantityField(field) && !/^-?[0-9０-９,]*(?:[.．][0-9０-９]*)?$/.test(value)) {
                                        event.target.value = pendingSheetCellEditsRef.current.get(`${rowIdx}:${colIdx}`)?.value ?? row[colIdx] ?? '';
                                        return;
                                      }
                                      updateSheetCell(rowIdx, colIdx, value);
                                    }}
                                  />
                                </div>
                                {pendingQuantityKeys.has(`${rowIdx}:${colIdx}`) ? (
                                  <div className="sheet-quantity-actions">
                                    <span>要確認</span>
                                    <button type="button" onClick={() => {
                                      setFocusedSheetCell({rowIndex: rowIdx, colIndex: colIdx});
                                      setOcrPreviewMode("original");
                                    }}>原本を見る</button>
                                    <button type="button" disabled={Boolean(busy)} onClick={() => confirmQuantityBlank(rowIdx, colIdx)}>空欄として確定</button>
                                  </div>
                                ) : null}
                              </td>
                            );
                          })}
                        </tr>
                      ))}
                    </tbody>
                  </table>);
}
