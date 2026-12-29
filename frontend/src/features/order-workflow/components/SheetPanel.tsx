import { useReviewFit } from "./useReviewFit";
import { useEffect, useRef, useState } from "react";
import { editableQuantities, isNumericQuantity, isQuantityField, pendingQuantities, quantityReview } from "../../../features/orders/sheetQuantities";
import { Button, Checkbox, Dialog, DialogActions, DialogContent, DialogTitle, Input, NativeSelect, TextField } from "@mui/material";
import type { WorkflowV2, OrderVersion, OrderDetail, PreSaveChecks, PreSaveStatus, QuadReviewPayload, HeaderAxisReviewPayload, RecognitionReviewPayload, RowAxisReviewPayload, FacilitySuggestionCandidate, ContextSuggestion, OcrResult, InspectionPayload, SheetPayload, OcrNumericCellItem, SheetAutoEditPatch, SheetAutoEditResult, SheetAnomalyWarning, TargetCellMapItem, OverlayBox, ConfidenceDisplayMode, Step3LayoutMode, OcrPreviewMode, OcrRunMode, OutputPreviewType, OutputPreview, LlmPromptPreset, FacilityOption, FacilityTemplateStatus, ExpandedCellCopyMode, FacilityTemplateColumn, WeekOption, WorkflowRevisionToken } from "../../../features/orders/workflowTypes";
import { normalizeSheetPayload } from "../helpers/sheet";
import type { WorkflowPanelProps } from "../types";
import { SheetReviewOverlay } from "./SheetReviewOverlay";
import { SheetReviewTools } from "./SheetReviewTools";
import { SheetGrid } from "./SheetGrid";

export function SheetPanel({ controller }: WorkflowPanelProps<"sheetPanel">) {
  const { workflow, expandedCellCopyMode, expandedCellCopySaving, sheetJson, setSheetJson, sheetJsonStale, setSheetJsonStale, sheetPayload, setVisibleStep, displayLoading, displayReadyRef, busy, step3LayoutMode, setStep3LayoutMode, setSheetPayload, pendingSheetCellEditsRef, markSheetDirty, step3PreviewImageUrl, effectiveAnomalyReviewConfirmed, effectiveSheetReviewConfirmed, canSaveSheet, canReviewQuad, anomalyWarnings, autoEditPatches, updateExpandedCellCopyMode, generateSheetFromSelectedOcr, refreshSheetJsonForDetails, focusSheetInput, confirmQuantityBlank, proposeSheetAutoEdit, applySheetAutoEditPatches, applyAnomalyCorrections, runAnomalyReview } = controller;
  const [compact, setCompact] = useState(true);
  const reviewPane = useReviewFit(compact, step3LayoutMode === "side-by-side", Boolean(sheetPayload));
  const checkedInput = useRef("");
  const checkLatest = useRef(runAnomalyReview);
  useEffect(() => { checkLatest.current = runAnomalyReview; });
  const generation = controller.sheetEditGenerationRef.current;
  const inputKey = JSON.stringify([workflow?.order_id, workflow?.selected_ocr_result_id, generation]);
  const canCheck = Boolean(controller.sheetAutoEditResult?.status !== "running"
    && !controller.pendingQuantityKeys.size && sheetPayload && workflow?.selected_ocr_result_id && !busy && !displayLoading
    && !controller.sheetConflict && !controller.error && !effectiveAnomalyReviewConfirmed);
  useEffect(() => {
    if (!canCheck || checkedInput.current === inputKey) return;
    const timeout = window.setTimeout(() => {
      if (generation !== controller.sheetEditGenerationRef.current || displayReadyRef.current !== "sheet") return;
      checkedInput.current = inputKey;
      void checkLatest.current();
    }, 1200);
    return () => window.clearTimeout(timeout);
  }, [inputKey, canCheck, generation, displayReadyRef, controller.sheetEditGenerationRef]);
  const prompt = !sheetPayload ? "読み取り結果から注文シートを開きます"
    : busy === "Step3 anomaly review" ? "数量の異常をチェックしています"
    : busy === "Step3 sheet review confirm" || busy === "Step3 sheet save" ? "確認したシートを保存しています"
    : controller.pendingQuantityKeys.size ? "要確認の欄を原本と見比べてください"
    : !effectiveAnomalyReviewConfirmed ? "原本と数量を見比べてください"
    : anomalyWarnings.length ? `異常候補${anomalyWarnings.length}件を原本と見比べてください`
    : "数量と備考が正しければ、確認して保存してください";
  const actions = {
    suggest: (<Button className="btn ghost workflow-ordinary-control" type="button" onClick={proposeSheetAutoEdit} disabled={Boolean(busy || !sheetPayload)}>
                AI自動補正を提案
              </Button>),
    apply: (<Button className="btn ghost workflow-ordinary-control" type="button" onClick={applySheetAutoEditPatches} disabled={!autoEditPatches.length || Boolean(busy)}>
                AI提案を反映
              </Button>),
    check: (<Button className="btn ghost workflow-ordinary-control" type="button" onClick={runAnomalyReview} disabled={Boolean(busy || !sheetPayload)}>
                異常チェック
              </Button>),
    correct: (<Button className="btn ghost workflow-ordinary-control" type="button" onClick={applyAnomalyCorrections} disabled={!anomalyWarnings.some((warning) => String(warning.suggested_value || "").trim()) || Boolean(busy)}>
                異常を補正
              </Button>),
  };
  return (<section className="panel step3-panel">
          {displayLoading ? <p role="status">編集シートを取得中...</p> : null}
          <fieldset disabled={displayLoading || displayReadyRef.current !== "sheet"} style={{border: 0, margin: 0, padding: 0, minWidth: 0}}>
          <h2 className="task-caption">注文確認</h2>
          <div className="next-actions sheet-guide" aria-live="polite">
            <strong className="task-prompt">{prompt}</strong>
            {sheetPayload && <div className="task-primary">
              {!effectiveAnomalyReviewConfirmed && (controller.error || checkedInput.current === inputKey) && !busy
                ? actions.check : <Button type="button" className="btn primary workflow-ordinary-control"
                  disabled={Boolean(busy || !effectiveAnomalyReviewConfirmed || (!canSaveSheet && (!step3PreviewImageUrl || effectiveSheetReviewConfirmed)))}
                  onClick={controller.confirmAndSave}>確認して保存</Button>}
            </div>}
          </div>
          {controller.pendingQuantityKeys.size > 0 && <Button type="button" onClick={() => {
            const first = pendingQuantities(sheetPayload)[0];
            if (first) focusSheetInput(first.row_index, first.col_index);
          }}>最初の要確認セルへ</Button>}
          {quantityReview(sheetPayload).length ? <details className="quantity-original-review">
            <summary>未確定の数量 {pendingQuantities(sheetPayload).length}件 / OCR原文を確認</summary>
            <div className="table-wrap"><table>
              <thead><tr><th>行</th><th>日付・献立</th><th>列</th><th>認識原文（数量には不採用）</th><th>確認</th></tr></thead>
              <tbody>{quantityReview(sheetPayload).map(item => {
                const value = sheetPayload?.rows[item.row_index]?.[item.col_index] || '';
                return <tr key={`${item.row_index}:${item.col_index}`}>
                  <td>{item.row_index + 1}</td>
                  <td>{sheetPayload?.rows[item.row_index]?.slice(0,3).join(' / ')}</td>
                  <td>{sheetPayload?.header[item.col_index] || item.field}</td>
                  <td style={{whiteSpace:'normal',overflowWrap:'anywhere',maxWidth:300}}>{item.raw_text}</td>
                  <td>{value ? '入力済み' : item.confirmed_blank ? '空欄確認済み' : <>
                    <Button type="button" disabled={Boolean(busy)} onClick={() => focusSheetInput(item.row_index,item.col_index)}>数量を入力</Button>
                    <Button type="button" disabled={Boolean(busy)} onClick={() => confirmQuantityBlank(item.row_index,item.col_index)}>空欄として確認</Button>
                  </>}</td>
                </tr>;
              })}</tbody>
            </table></div>
          </details> : null}
          {!workflow?.selected_ocr_result_id ? (
            <div className="notice warning">
              正解OCRが未選択です。Step2でOCR結果を一つ選択するまで、シート生成・保存はできません。
            </div>
          ) : null}
          <div className="row-actions step3-top-actions">
            <div className="step3-top-actions-left">
              <Button type="button" onClick={() => setCompact(value => !value)}>{compact ? "標準サイズ" : "コンパクト表示"}</Button>
              <details className="work-details"><summary>シートの復旧</summary>
              <Button disabled={Boolean(busy)} onClick={() => setVisibleStep(2)}>読取履歴を開く</Button>
              <Button disabled={Boolean(busy || !canReviewQuad)} onClick={() => setVisibleStep(1.5)}>4点確認・補正</Button>
              <Button
                className="btn workflow-ordinary-control"
                type="button"
                onClick={generateSheetFromSelectedOcr}
                disabled={Boolean(busy || sheetPayload || workflow?.saved_sheet_id || !workflow?.selected_ocr_result_id)}
              >
                {busy === "Step3 sheet source" ? "原本を検証してシート生成中..." : "シート作成を再試行"}
              </Button></details>
              <details className="work-details"><summary>その他の確認・補正</summary>
                <div className="next-actions">
                  {(effectiveAnomalyReviewConfirmed || (!controller.error && checkedInput.current !== inputKey)) && actions.check}
                  {actions.suggest}{actions.apply}{actions.correct}
                </div>
              <span className={["pre-save-checks", effectiveAnomalyReviewConfirmed && effectiveSheetReviewConfirmed ? "ready" : ""].filter(Boolean).join(" ")}>
                異常チェック: {effectiveAnomalyReviewConfirmed ? "済" : "未"} / シート確認: {effectiveSheetReviewConfirmed ? "済" : "未"}
              </span>
              </details>
            </div>
            <details className="work-details"><summary>表示・コピー設定</summary>
            <div className="step3-top-actions-right">
              <Button
                className="btn ghost workflow-ordinary-control"
                type="button"
                onClick={() => setStep3LayoutMode((current) => (current === "side-by-side" ? "stacked" : "side-by-side"))}
              >
                {step3LayoutMode === "side-by-side" ? "上下表示に切替" : "左右表示に切替"}
              </Button>
              <label className="toolbar-field expanded-cell-toggle">
                <span>拡大セルコピー</span>
                <NativeSelect disableUnderline className="workflow-ordinary-control"
                  value={expandedCellCopyMode}
                  onChange={(event) => void updateExpandedCellCopyMode(event.target.value as ExpandedCellCopyMode)}
                  disabled={Boolean(busy || expandedCellCopySaving)}
                >
                  <option value="auto">自動</option>
                  <option value="enabled">ON</option>
                  <option value="disabled">OFF</option>
                </NativeSelect>
              </label>
            </div>
          <p className="subtle">
            拡大セルコピーは、merged cell施設で同じ食区分内へ数量を反映する設定です。変更後は選択OCRからシートを再生成してください。
          </p>
            </details>
          </div>
          {sheetPayload ? (
            <div ref={reviewPane} className={`step3-workspace ${step3LayoutMode}`}>
              <SheetReviewOverlay
                pdfError={controller.pdfError}
                ocrPreviewMode={controller.ocrPreviewMode}
                setOcrPreviewMode={controller.setOcrPreviewMode}
                focusedSheetCell={controller.focusedSheetCell}
                setOverlayImageSize={controller.setOverlayImageSize}
                overlayImageRef={controller.overlayImageRef}
                selectedOcr={controller.selectedOcr}
                step3PreviewImageUrl={controller.step3PreviewImageUrl}
                step3PreviewPdfUrl={controller.step3PreviewPdfUrl}
                canRenderSheetReviewValues={controller.canRenderSheetReviewValues}
                sheetReviewItems={controller.sheetReviewItems}
                focusedTargetBox={controller.focusedTargetBox}
                focusedRowBox={controller.focusedRowBox}
                focusedColumnBox={controller.focusedColumnBox}
              />
              <div className="step3-sheet-pane">
                <SheetReviewTools
          sheetPayload={controller.sheetPayload}
          busy={controller.busy}
          message={controller.message}
          error={controller.error}
          ocrConfidenceDisplayMode={controller.ocrConfidenceDisplayMode}
          setOcrConfidenceDisplayMode={controller.setOcrConfidenceDisplayMode}
          sheetAutoEditResult={controller.sheetAutoEditResult}
          selectedAutoEditIndex={controller.selectedAutoEditIndex}
          selectedAnomalyIndex={controller.selectedAnomalyIndex}
          columnFillTarget={controller.columnFillTarget}
          setColumnFillTarget={controller.setColumnFillTarget}
          columnFillValue={controller.columnFillValue}
          setColumnFillValue={controller.setColumnFillValue}
          swapLeftColumn={controller.swapLeftColumn}
          setSwapLeftColumn={controller.setSwapLeftColumn}
          swapRightColumn={controller.swapRightColumn}
          setSwapRightColumn={controller.setSwapRightColumn}
          quantityColumnOptions={controller.quantityColumnOptions}
          anomalyReview={controller.anomalyReview}
          anomalyWarnings={controller.anomalyWarnings}
          ocrOverlayItemMap={controller.ocrOverlayItemMap}
          selectAnomalyWarning={controller.selectAnomalyWarning}
          selectAutoEditPatch={controller.selectAutoEditPatch}
          fillQuantityColumn={controller.fillQuantityColumn}
          swapQuantityColumns={controller.swapQuantityColumns}
          applyVisibleOcrSuggestions={controller.applyVisibleOcrSuggestions}
          applySingleSheetAutoEditPatch={controller.applySingleSheetAutoEditPatch}
          dismissSingleSheetAutoEditPatch={controller.dismissSingleSheetAutoEditPatch}
          applySingleAnomalyCorrection={controller.applySingleAnomalyCorrection}
          dismissSingleAnomalyWarning={controller.dismissSingleAnomalyWarning} />
                <div className={compact ? "sheet-table-wrap sheet-compact" : "sheet-table-wrap"}>
                  <SheetGrid
                    sheetPayload={controller.sheetPayload}
                    busy={controller.busy}
                    setOcrPreviewMode={controller.setOcrPreviewMode}
                    setFocusedSheetCell={controller.setFocusedSheetCell}
                    pendingSheetCellEditsRef={controller.pendingSheetCellEditsRef}
                    ocrConfidenceDisplayMode={controller.ocrConfidenceDisplayMode}
                    selectedAutoEditIndex={controller.selectedAutoEditIndex}
                    selectedAnomalyIndex={controller.selectedAnomalyIndex}
                    pendingQuantityKeys={controller.pendingQuantityKeys}
                    anomalyCellMap={controller.anomalyCellMap}
                    autoEditCellMap={controller.autoEditCellMap}
                    ocrOverlayItemMap={controller.ocrOverlayItemMap}
                    flushPendingSheetCellEdits={controller.flushPendingSheetCellEdits}
                    updateSheetCell={controller.updateSheetCell}
                    confirmQuantityBlank={controller.confirmQuantityBlank}
                    handleSheetInputKeyDown={controller.handleSheetInputKeyDown}
                  />
                </div>
              </div>
            </div>
          ) : (
            <p className="subtle">原本と読取結果を確認しています。失敗した場合は「シートの復旧」から再試行してください。</p>
          )}
          <details
            className="json-details"
            onToggle={(event) => {
              if (event.currentTarget.open && sheetJsonStale) {
                refreshSheetJsonForDetails();
              }
            }}
          >
            <summary>保存予定JSONを確認</summary>
            <Input inputProps={{ "spellCheck": false }} disableUnderline multiline className="workflow-ordinary-control"
              value={sheetJson}
              onChange={(event) => {
                const nextJson = event.target.value;
                setSheetJson(nextJson);
                markSheetDirty();
                setSheetJsonStale(false);
                pendingSheetCellEditsRef.current.clear();
                try {
                  const parsed = normalizeSheetPayload(JSON.parse(nextJson));
                  setSheetPayload(parsed);
                } catch {
                  setSheetPayload(null);
                }
              }}
            />
          </details>
          </fieldset>
        </section>);
}
