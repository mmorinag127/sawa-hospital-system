import { ThemeProvider } from "@mui/material/styles";
import { JobStatus, sawaTheme } from "@sawa/ui";
import TopNav from "../../../components/TopNav";
import { Button, Checkbox, Dialog, DialogActions, DialogContent, DialogTitle, Input, NativeSelect, TextField } from "@mui/material";
import Link from "next/link";
import { resolveCanonicalFacility, canonicalFacilityResolutionMessage, isPositiveWorkflowRevision, sameRecordedValue, sameQuadOverrideSource, workflowRevisionTokenFromRead } from "../../../features/orders/workflowContracts";
import OutputHistoryPanel from "../../../components/OutputHistoryPanel";
import { formatDietType } from "../helpers/facilityTemplate";
import { describeWorkflowBlocker } from "../helpers/formatting";
import { WORKFLOW_READ_PENDING_MESSAGE } from "../constants";
import type { WorkflowPanelProps } from "../types";
import { WorkflowStatusPanel } from "./WorkflowStatusPanel";
import { WorkflowStepper } from "./WorkflowStepper";
import { ContextPanel } from "./ContextPanel";
import { QuadReviewPanel } from "./QuadReviewPanel";
import { HeaderAxisPanel } from "./HeaderAxisPanel";
import { RowAxisPanel } from "./RowAxisPanel";
import { OcrSelectionPanel } from "./OcrSelectionPanel";
import { SheetPanel } from "./SheetPanel";
import { OutputPanel } from "./OutputPanel";
import { LineagePanel } from "./LineagePanel";
import { OrderWorkflowStyles } from "./OrderWorkflowStyles";

const menuFieldLabels: Record<string, string> = {
  qty_per_serving: "1人前数量", unit_type: "単位", menu_identity: "献立の対応",
  date: "日付", daypart: "食事帯", menu_name: "献立名", diet_type: "食種",
  quantity: "注文数量", candidate_line: "注文行", candidate_lines: "注文行",
};

export function OrderWorkflowScreen({ controller }: WorkflowPanelProps) {
  const { router, orderId, workflow, visibleStep, setVisibleStep, quadContextGenerationRef, message, error, sheetConflict, sheetEditGenerationRef, workflowRevisionRef, sheetDirty, effectiveSelectedDocumentId, workingInputGenerationRef, outputEditorSignature, captureOutputInput, ownsOutputInput, effectiveWeekStart, menuAmountResolution, ocrBindingError, ocrJobErrorMessage, ocrJobRecoveryAction, geometryReviewPending, visibleWorkflowBlockers, recognitionReviewPending, workflowInputReady } = controller;
  return ((
    <ThemeProvider theme={sawaTheme}>
    <main className="order-workflow-v2-root page workflow-v2-page">
      <header className="hero">
        <div>
          <p className="eyebrow">Workflow V2</p>
          <h1>注文処理 v2</h1>
          <p className="subtle">DB workflow state と artifact lineage だけで step を進めます。</p>
        </div>
        <TopNav />
      </header>

      {sheetDirty ? (
        <p className="workflow-warning">
          シートに未保存の編集があります。再読込やOCR進捗更新では編集中の値を置き換えません。
        </p>
      ) : null}

      <WorkflowStatusPanel controller={controller} />

      {message ? <div className="notice success">{message}</div> : null}
      {error && !(visibleWorkflowBlockers.includes("menu_amount_unresolved")
        && error === describeWorkflowBlocker("menu_amount_unresolved")) ? <div className="notice error">{error}</div> : null}
      {sheetConflict?.orderId === orderId && sheetConflict.documentId === effectiveSelectedDocumentId ? (
        <section className="notice warning" aria-label="編集中と最新保存の差分">
          <strong>編集中と最新保存の差分{sheetConflict.revision !== null ? `（最新版 ${sheetConflict.revision}）` : ""}</strong>
          <ul>{sheetConflict.details.map((detail, index) => <li key={index}>{detail}</li>)}</ul>
          <a href={router.asPath} target="_blank" rel="noopener noreferrer">最新の注文を別タブで開く</a>
        </section>
      ) : null}
      {ocrJobErrorMessage && (workflow?.ocr_job?.status === "failed" || ocrBindingError) ? (
        <div className={recognitionReviewPending || geometryReviewPending ? "notice warning" : "notice error"}>
          {geometryReviewPending ? <><strong>原本の位置確認待ち</strong> {ocrJobErrorMessage}</> : recognitionReviewPending ? <><strong>読み取り結果の確認待ち</strong><details><summary>認識実行時のエラー詳細</summary>{ocrJobErrorMessage}</details></> : <><strong>{ocrBindingError ? "OCR参照エラー:" : "OCR失敗:"}</strong> {ocrJobErrorMessage}</>}
          {ocrJobRecoveryAction === "review_or_edit_quad" ? (
            <span>
              {" "}Step1.5で推定4点を確認してください。
              <Button className="inline-action-btn workflow-ordinary-control" type="button" onClick={() => setVisibleStep(1.5)}>
                4点を確認/補正
              </Button>
            </span>
          ) : null}
        </div>
      ) : null}
      {visibleWorkflowBlockers.length ? (
        <div className="notice error">
          {visibleWorkflowBlockers.map(describeWorkflowBlocker).join(" / ")}
          {visibleWorkflowBlockers.includes("menu_amount_unresolved") ? (() => {
            const lines = menuAmountResolution?.affected_lines ?? [];
            const details = new Set(lines.map(line => {
              const menu = line.is_garnish
                ? `${line.parent_menu_name || ""}（付け合わせ：${line.menu_name}）` : line.menu_name;
              const context = [line.date, line.daypart, menu, line.diet_type && formatDietType(line.diet_type), line.area_id];
              const fields = line.unresolved_fields.map(field => menuFieldLabels[field] || field);
              return `${context.filter(Boolean).join(" / ")}（要確認：${fields.join("・")}）`;
            }));
            const months = new Set(lines.map(line => line.date?.slice(0, 7)).filter(month => month && /^\d{4}-\d{2}$/.test(month)));
            const fallback = (effectiveWeekStart || workflow?.week_start || "").slice(0, 7);
            if (!months.size && /^\d{4}-\d{2}$/.test(fallback)) months.add(fallback);
            return (
              <>
                {Array.from(details, detail => <div key={detail}>{detail}</div>)}
                <div style={{ display: "flex", flexWrap: "wrap", gap: "12px", marginTop: "8px" }}>
                  {Array.from(months, month => (
                    <Link key={month} className="ghost-link" href={`/menus/${month}`}>
                      {`月次メニュー(${month})で登録`}
                    </Link>
                  ))}
                  <Link className="ghost-link" href="/menu-masters">
                    メニューマスターで登録
                  </Link>
                  <Link className="ghost-link" href="/menu-rules">
                    メニュールールで設定
                  </Link>
                </div>
              </>
            );
          })() : null}
        </div>
      ) : null}

      <WorkflowStepper
          visibleStep={controller.visibleStep}
          setVisibleStep={controller.setVisibleStep}
          stepLabels={controller.stepLabels} />

      {workflowInputReady ? <section className="step-page">
        {visibleStep === 1 ? (
        <ContextPanel controller={controller} />
        ) : null}

        {visibleStep === 1.5 ? (
        <QuadReviewPanel
          quadReviewLoading={controller.quadReviewLoading}
          quadReviewMessage={controller.quadReviewMessage}
          manualQuadMode={controller.manualQuadMode}
          setManualQuadMode={controller.setManualQuadMode}
          manualQuadPoints={controller.manualQuadPoints}
          setManualQuadPoints={controller.setManualQuadPoints}
          busy={controller.busy}
          quadReview={controller.quadReview}
          beginWorkflowEditorEdit={controller.beginWorkflowEditorEdit}
          loadQuadReview={controller.loadQuadReview}
          saveQuadAndRerun={controller.saveQuadAndRerun}
          handleQuadImageClick={controller.handleQuadImageClick}
          quadImageSrc={controller.quadImageSrc}
          quadImageWidth={controller.quadImageWidth}
          quadImageHeight={controller.quadImageHeight}
          suggestedQuad={controller.suggestedQuad}
          activeQuad={controller.activeQuad}
          quadPolylinePoints={controller.quadPolylinePoints} />
        ) : null}

        {visibleStep === 1.6 ? (
        <HeaderAxisPanel
          setVisibleStep={controller.setVisibleStep}
          headerAxisLoading={controller.headerAxisLoading}
          headerAxisMessage={controller.headerAxisMessage}
          setHeaderAxisMessage={controller.setHeaderAxisMessage}
          headerAxisXs={controller.headerAxisXs}
          setDraggingHeaderAxisIndex={controller.setDraggingHeaderAxisIndex}
          headerAxisTimeoutSeconds={controller.headerAxisTimeoutSeconds}
          setHeaderAxisTimeoutSeconds={controller.setHeaderAxisTimeoutSeconds}
          selectedHeaderAxisIndex={controller.selectedHeaderAxisIndex}
          setSelectedHeaderAxisIndex={controller.setSelectedHeaderAxisIndex}
          headerAxisAddMode={controller.headerAxisAddMode}
          setHeaderAxisAddMode={controller.setHeaderAxisAddMode}
          busy={controller.busy}
          message={controller.message}
          headerAxisReview={controller.headerAxisReview}
          loadHeaderAxisReview={controller.loadHeaderAxisReview}
          saveHeaderAxisAndRerun={controller.saveHeaderAxisAndRerun}
          deleteSelectedHeaderAxis={controller.deleteSelectedHeaderAxis}
          resetHeaderAxisXs={controller.resetHeaderAxisXs}
          handleHeaderAxisPointerMove={controller.handleHeaderAxisPointerMove}
          handleHeaderAxisCanvasClick={controller.handleHeaderAxisCanvasClick}
          headerAxisImageSrc={controller.headerAxisImageSrc}
          headerAxisImageWidth={controller.headerAxisImageWidth}
          headerAxisImageHeight={controller.headerAxisImageHeight}
          headerAxisCropX0={controller.headerAxisCropX0}
          headerAxisCropY0={controller.headerAxisCropY0}
          headerAxisDisplayYLevels={controller.headerAxisDisplayYLevels}
          headerAxisExpectedCount={controller.headerAxisExpectedCount}
          headerAxisCountWarning={controller.headerAxisCountWarning} />
        ) : null}

        {visibleStep === 1.7 ? (
        <RowAxisPanel
          setVisibleStep={controller.setVisibleStep}
          rowAxisLoading={controller.rowAxisLoading}
          rowAxisMessage={controller.rowAxisMessage}
          setRowAxisMessage={controller.setRowAxisMessage}
          rowAxisYs={controller.rowAxisYs}
          rowDayBoundaries={controller.rowDayBoundaries}
          setRowDayBoundaries={controller.setRowDayBoundaries}
          setDraggingRowAxisIndex={controller.setDraggingRowAxisIndex}
          selectedRowAxisIndex={controller.selectedRowAxisIndex}
          setSelectedRowAxisIndex={controller.setSelectedRowAxisIndex}
          rowAxisAddMode={controller.rowAxisAddMode}
          setRowAxisAddMode={controller.setRowAxisAddMode}
          busy={controller.busy}
          message={controller.message}
          rowAxisReview={controller.rowAxisReview}
          beginWorkflowEditorEdit={controller.beginWorkflowEditorEdit}
          loadRowAxisReview={controller.loadRowAxisReview}
          saveRowAxisAndRerun={controller.saveRowAxisAndRerun}
          deleteSelectedRowAxis={controller.deleteSelectedRowAxis}
          resetRowAxisYs={controller.resetRowAxisYs}
          handleRowAxisPointerMove={controller.handleRowAxisPointerMove}
          handleRowAxisCanvasClick={controller.handleRowAxisCanvasClick}
          rowAxisImageSrc={controller.rowAxisImageSrc}
          rowAxisImageWidth={controller.rowAxisImageWidth}
          rowAxisImageHeight={controller.rowAxisImageHeight}
          rowAxisWarning={controller.rowAxisWarning} />
        ) : null}

        {visibleStep === 2 ? (
        <OcrSelectionPanel
          ocrResults={controller.ocrResults}
          ocrHistoryBeforeId={controller.ocrHistoryBeforeId}
          ocrHistoryLoading={controller.ocrHistoryLoading}
          setVisibleStep={controller.setVisibleStep}
          displayLoading={controller.displayLoading}
          displayReadyRef={controller.displayReadyRef}
          pdfError={controller.pdfError}
          busy={controller.busy}
          setError={controller.setError}
          ocrPreviewMode={controller.ocrPreviewMode}
          setOcrPreviewMode={controller.setOcrPreviewMode}
          selectedOcr={controller.selectedOcr}
          pdfUrl={controller.pdfUrl}
          canReviewQuad={controller.canReviewQuad}
          loadOcrHistoryPage={controller.loadOcrHistoryPage}
          loadOcrResultDetail={controller.loadOcrResultDetail}
          openRecognitionResume={controller.openRecognitionResume}
          loadRecognitionAcceptance={controller.loadRecognitionAcceptance}
          selectOcr={controller.selectOcr}
          deleteOcr={controller.deleteOcr} />
        ) : null}

        {visibleStep === 3 ? (
        <SheetPanel controller={controller} />
        ) : null}

        {visibleStep === 4 ? (
        <OutputPanel controller={controller} />
        ) : null}
      </section> : <p role={workflow ? "alert" : "status"}>
        {workflow ? "注文情報の版を確認できません。再読込してください。" : WORKFLOW_READ_PENDING_MESSAGE}
      </p>}

      {typeof workflow?.output_bundle_id === "string" && workflow.output_bundle_id.trim()
        && workflow.output_bundle_id === workflow.output_bundle_id.trim()
        && isPositiveWorkflowRevision(workflowRevisionRef.current?.revision) ? <OutputHistoryPanel orderId={orderId} documentId={effectiveSelectedDocumentId}
        workflowRevision={workflowRevisionRef.current?.revision ?? null} route={router.asPath}
        currentOutputBundleId={workflow?.output_bundle_id ?? null}
        inputKey={[quadContextGenerationRef.current, workingInputGenerationRef.current, sheetEditGenerationRef.current, outputEditorSignature()]}
        captureOwner={() => { const own=captureOutputInput(); return () => ownsOutputInput(own); }} /> : null}

      <LineagePanel
        orderId={controller.orderId}
        workflow={controller.workflow}
        rawInspection={controller.rawInspection}
        rawInspectionJson={controller.rawInspectionJson}
        navigation={controller.navigation}
        currentStateLabel={controller.currentStateLabel}
        loadRawInspection={controller.loadRawInspection}
      />

      <OrderWorkflowStyles />
    </main>
    </ThemeProvider>
  ));
}
