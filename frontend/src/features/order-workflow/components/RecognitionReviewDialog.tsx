import { Button, Checkbox, Dialog, DialogActions, DialogContent, DialogTitle, Input, NativeSelect, TextField } from "@mui/material";
import { recognitionReviewReason } from "../constants";
import type { OrderWorkflowController } from "../types";


export function RecognitionReviewDialog({ recognitionReview, recognitionValues, setRecognitionValues, recognitionReviewMode, busy, setError, capturePageOwner, ownsPageInput, recognitionReviewOwnerRef, saveRecognitionReview, acceptRecognitionReview, recognitionDisplayCells, canEditRecognitionReview, beginRecognitionEdit, closeRecognitionReview }: Pick<OrderWorkflowController,
  "recognitionReview" | "recognitionValues" | "setRecognitionValues" | "recognitionReviewMode" | "busy" | "setError" | "capturePageOwner" | "ownsPageInput" | "recognitionReviewOwnerRef" | "saveRecognitionReview" | "acceptRecognitionReview" | "recognitionDisplayCells" | "canEditRecognitionReview" | "beginRecognitionEdit" | "closeRecognitionReview">) {
  return (<Dialog container={() => document.querySelector("main.order-workflow-v2-root")} open={recognitionReview !== null} onClose={closeRecognitionReview} fullWidth maxWidth="md">
            <DialogTitle>{recognitionReviewMode === "adopt" ? "読み取り結果の確認・採用" : "セル画像の確認・訂正"}</DialogTitle>
            <DialogContent>
              <p role="alert">{recognitionReview?.error_detail}</p>
              {recognitionReviewMode === "resume" && recognitionReview?.mode === "diagnostic_subset/v1" ? <p>要確認セルのみ訂正します。認識済み{recognitionReview.retained_cell_count}セルは元の値を保持します。</p> : null}
              <p>未確認 {recognitionDisplayCells.filter(cell => !(cell.cell in recognitionValues)).length} セル</p>
              {recognitionReviewMode === "adopt" ? <Button disabled={Boolean(busy)} onClick={() => {
                const owner = capturePageOwner(), dialogOwner = recognitionReviewOwnerRef.current;
                if (!canEditRecognitionReview()) return;
                if (!window.confirm(`要確認の${recognitionDisplayCells.length}セルをすべて空欄として採用しますか？読み取り原文は履歴に残ります。`)) return;
                if (!ownsPageInput(owner) || recognitionReviewOwnerRef.current !== dialogOwner || !canEditRecognitionReview()) return;
                if (!beginRecognitionEdit()) return;
                setRecognitionValues(Object.fromEntries(recognitionDisplayCells.map(cell => [cell.cell, ""])));
              }}>要確認の全セルを空欄に指定</Button> : null}
              <div style={{display: "grid", gridTemplateColumns: "repeat(auto-fit, minmax(180px, 1fr))", gap: 12}}>
                {recognitionDisplayCells.map(cell => <div key={cell.cell}>
                  <img src={`data:image/png;base64,${cell.image_png_base64}`} alt={`${cell.cell}のFAX原画像`} style={{width: "100%", height: 72, objectFit: "contain"}} />
                  {recognitionReview?.review_cells?.filter(item => item.sheet_cell === cell.cell).map(item =>
                    <p key={item.sheet_cell}>読み取り原文: 「{item.raw_text}」<br />{recognitionReviewReason(item.reason)}</p>)}
                  <TextField label={cell.cell} size="small" value={recognitionValues[cell.cell] ?? ""} disabled={Boolean(busy)}
                    slotProps={{htmlInput: {inputMode: "numeric", pattern: "[0-9]*"}}}
                    onChange={event => {const value=event.target.value; if (/^[0-9]*$/.test(value) && beginRecognitionEdit()) {setRecognitionValues(current => ({...current, [cell.cell]: value}));}}} />
                  <label><Checkbox size="small" disabled={Boolean(busy)} checked={recognitionValues[cell.cell] === ""}
                    onChange={event => {if (!beginRecognitionEdit()) return; const checked=event.target.checked; setRecognitionValues(current => {const next={...current}; if(checked) next[cell.cell]=""; else delete next[cell.cell]; return next;});}} />空欄</label>
                </div>)}
              </div>
            </DialogContent>
            <DialogActions>
              <Button disabled={Boolean(busy)} onClick={closeRecognitionReview}>閉じる</Button>
              <Button disabled={Boolean(busy) || !recognitionDisplayCells.length || recognitionDisplayCells.some(cell => !(cell.cell in recognitionValues))} onClick={() => {
                if (!canEditRecognitionReview()) {setError("入力版が変わりました。セル画像を再取得してください。"); return;}
                return recognitionReviewMode === "adopt" ? acceptRecognitionReview() : saveRecognitionReview();
              }}>{recognitionReviewMode === "adopt" ? "確認した値を採用して次へ" : "手入力を保存"}</Button>
            </DialogActions>
          </Dialog>);
}
