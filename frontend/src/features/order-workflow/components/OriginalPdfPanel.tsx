import { memo } from "react";
import type { OrderWorkflowController } from "../types";

type Props = Pick<OrderWorkflowController, "pdfError" | "pdfUrl">;

export const OriginalPdfPanel = memo(function OriginalPdfPanel({ pdfError, pdfUrl }: Props) {
  return (<div className="pdf-preview-panel">
            <div className="pdf-preview-header">
              <div>
                <h3>原本PDF</h3>
                <p className="subtle">施設と週次の確認用です。</p>
              </div>
            </div>
            {pdfUrl ? (
              <iframe title="workflow-v2-original-pdf" src={pdfUrl} className="pdf-frame pdf-frame-wide" />
            ) : (
              <div className="pdf-placeholder">{pdfError || "PDFを読み込み中..."}</div>
            )}
          </div>);
});
