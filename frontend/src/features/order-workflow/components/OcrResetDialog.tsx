import { Button, Checkbox, Dialog, DialogActions, DialogContent, DialogTitle, Input, NativeSelect, TextField } from "@mui/material";

import type { OrderWorkflowController } from "../types";


export function OcrResetDialog({ orderId, ocrResetPrompt, setOcrResetPrompt, busy, confirmOcrReset }: Pick<OrderWorkflowController,
  "orderId" | "ocrResetPrompt" | "setOcrResetPrompt" | "busy" | "confirmOcrReset">) {
  return (<Dialog container={() => document.querySelector("main.order-workflow-v2-root")} open={ocrResetPrompt !== null} onClose={() => setOcrResetPrompt(null)} fullWidth maxWidth="sm" aria-labelledby="ocr-reset-title">
            <DialogTitle id="ocr-reset-title">OCR選択を解除しますか？</DialogTitle>
            <DialogContent><p>{ocrResetPrompt?.orderId}</p><p>現行のOCR・シート・出力の選択を解除し、要確認に戻します。原本、OCR履歴、保存済みシート、手動編集は削除しません。</p></DialogContent>
            <DialogActions><Button onClick={() => setOcrResetPrompt(null)}>キャンセル</Button><Button disabled={Boolean(busy)} onClick={confirmOcrReset}>履歴を保持して解除する</Button></DialogActions>
          </Dialog>);
}
