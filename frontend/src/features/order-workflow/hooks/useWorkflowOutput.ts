import { type KeyboardEvent, type MouseEvent, useEffect, useMemo, useRef, useState } from "react";
import type { WorkflowV2, OrderVersion, OrderDetail, PreSaveChecks, PreSaveStatus, QuadReviewPayload, HeaderAxisReviewPayload, RecognitionReviewPayload, RowAxisReviewPayload, FacilitySuggestionCandidate, ContextSuggestion, OcrResult, InspectionPayload, SheetPayload, OcrNumericCellItem, SheetAutoEditPatch, SheetAutoEditResult, SheetAnomalyWarning, TargetCellMapItem, OverlayBox, ConfidenceDisplayMode, Step3LayoutMode, OcrPreviewMode, OcrRunMode, OutputPreviewType, OutputPreview, LlmPromptPreset, FacilityOption, FacilityTemplateStatus, ExpandedCellCopyMode, FacilityTemplateColumn, WeekOption, WorkflowRevisionToken } from "../../../features/orders/workflowTypes";
import { resolveCanonicalFacility, canonicalFacilityResolutionMessage, isPositiveWorkflowRevision, sameRecordedValue, sameQuadOverrideSource, workflowRevisionTokenFromRead } from "../../../features/orders/workflowContracts";
import { formatJson, weekValueFromRange, weekRangeFromValue, describeWorkflowBlocker, stateLabel, formatFacilityLabel, contextSuggestionWeekValue, stepIndexForState, normalizeExpandedCellCopyMode, formatApiError } from "../helpers/formatting";
import { editableQuantities, isNumericQuantity, isQuantityField, pendingQuantities, quantityReview } from "../../../features/orders/sheetQuantities";
import { apiClient, hasActiveSessionAuthHeader } from "../../../services/apiClient";
import type { WorkflowRuntime } from "../runtime";

export function useWorkflowOutput(runtime: WorkflowRuntime) {

  const [amountFailure, setAmountFailure] = useState<{
    orderId: string;
    revision: WorkflowV2["revision"];
    sheetId: WorkflowV2["saved_sheet_id"];
    workflowRef: WorkflowV2 | null;
    displayEpoch: number;
    resolution: OrderDetail["menu_amount_resolution"];
  } | null>(null);

  const recordAmountFailure = (err: any) => {
    const detail = err?.response?.data?.detail;
    const resolution = detail?.menu_amount_resolution;
    if (detail?.error === "menu_amount_unresolved" && Array.isArray(resolution?.affected_lines)) {
      setAmountFailure({
        orderId: runtime.orderId,
        revision: runtime.workflow?.revision,
        sheetId: runtime.workflow?.saved_sheet_id,
        workflowRef: runtime.workflow ?? null,
        displayEpoch: runtime.displayEpoch,
        resolution,
      });
    }
  };

  useEffect(() => {
    setAmountFailure((prev) =>
      prev
      && prev.orderId === runtime.orderId
      && prev.workflowRef === (runtime.workflow ?? null)
      && prev.displayEpoch === runtime.displayEpoch
        ? prev
        : null,
    );
  });

  const [downloadMessage, setDownloadMessage] = useState<string>("");
  const [outputPreview, setOutputPreview] = useState<OutputPreview | null>(null);
  const [outputPreviewMessage, setOutputPreviewMessage] = useState<string>("");
  const [outputPreviewLoading, setOutputPreviewLoading] = useState<boolean>(false);
  const invokeOutputEditorSignature = ((...args: any[]) => {
    const { workflowEditorVersionsRef } = runtime;
    const outputEditorSignature = () => Object.fromEntries(
    Object.entries(workflowEditorVersionsRef.current)
      .filter(([,value]) => value.generation!==0)
      .map(([key,value]) => [key,value.generation]),
  );
    return outputEditorSignature(...args as Parameters<typeof outputEditorSignature>);
  }) as WorkflowRuntime["outputEditorSignature"];

  const invokeCaptureOutputInput = ((...args: any[]) => {
    const { sheetEditGenerationRef, workflowRevisionRef, capturePageOwner, outputEditorSignature } = runtime;
    const captureOutputInput = () => ({
    page:capturePageOwner(),
    revision:workflowRevisionRef.current ? {...workflowRevisionRef.current} : null,
    sheetGeneration:sheetEditGenerationRef.current,
    editors:outputEditorSignature(),
  });
    return captureOutputInput(...args as Parameters<typeof captureOutputInput>);
  }) as WorkflowRuntime["captureOutputInput"];

  const invokeOwnsOutputInput = ((...args: any[]) => {
    const { orderId, workflow, sheetEditGenerationRef, workflowRevisionRef, ownsPageInput, outputEditorSignature, captureOutputInput } = runtime;
    const ownsOutputInput = (own:ReturnType<typeof captureOutputInput>) => ownsPageInput(own.page)
    && workflow?.order_id===own.page.context.orderId
    && own.revision!==null && sameRecordedValue(own.revision,workflowRevisionRef.current)
    && own.sheetGeneration===sheetEditGenerationRef.current
    && sameRecordedValue(own.editors,outputEditorSignature());
    return ownsOutputInput(...args as Parameters<typeof ownsOutputInput>);
  }) as WorkflowRuntime["ownsOutputInput"];

  const invokeRetireOutput = ((...args: any[]) => {
    const { outputGenerationsRef, outputOwnersRef } = runtime;
    const retireOutput = (group:"download"|"preview", updateState=true) => {
    ++outputGenerationsRef.current[group]; delete outputOwnersRef.current[group];
    if (!updateState) return;
    if (group==="download") setDownloadMessage("");
    else { setOutputPreviewLoading(false); setOutputPreviewMessage(""); setOutputPreview(null); }
  };
    return retireOutput(...args as Parameters<typeof retireOutput>);
  }) as WorkflowRuntime["retireOutput"];

  const invokeBeginOutput = ((...args: any[]) => {
    const { outputGenerationsRef, captureOutputInput, outputOwnersRef, ownsOutputInput, retireOutput } = runtime;
    const beginOutput = (group:"download"|"preview") => {
    retireOutput(group);
    const own=captureOutputInput(), operation=outputGenerationsRef.current[group];
    if (!ownsOutputInput(own)) return null;
    outputOwnersRef.current[group]=own;
    return () => operation===outputGenerationsRef.current[group] && ownsOutputInput(own);
  };
    return beginOutput(...args as Parameters<typeof beginOutput>);
  }) as WorkflowRuntime["beginOutput"];

  const invokeOwnsOutputPopup = ((...args: any[]) => {
        const ownsOutputPopup = (popup:Window|null, original:Document|null) => {
    try { return !!popup && !popup.closed && original!==null && popup.document===original && popup.location.href==="about:blank"; }
    catch { return false; }
  };
    return ownsOutputPopup(...args as Parameters<typeof ownsOutputPopup>);
  }) as WorkflowRuntime["ownsOutputPopup"];

  const invokeCaptureOutputPopup = ((...args: any[]) => {
    const { ownsOutputPopup } = runtime;
    const captureOutputPopup = (popup:Window|null) => {
    const original=popup ? popup.document : null;
    let retired=false;
    const retire=() => { retired=true; };
    const events=["beforeunload","pagehide","hashchange","popstate"] as const;
    events.forEach(event => popup?.addEventListener(event,retire));
    return {
      current:() => !retired && ownsOutputPopup(popup,original),
      release:() => {
        try { events.forEach(event => popup?.removeEventListener(event,retire)); }
        catch { /* A navigated popup is no longer ours. */ }
      },
    };
  };
    return captureOutputPopup(...args as Parameters<typeof captureOutputPopup>);
  }) as WorkflowRuntime["captureOutputPopup"];

  const invokeRunBagging = ((...args: any[]) => {
    const { orderId, sheetPayloadRef, executeWorkflowMutation, menuAmountBlocker, menuAmountUnresolved, runAction } = runtime;
    const runBagging = () =>
    runAction("Step4 bagging", async ({ adopt }) => {
      if (menuAmountUnresolved) throw new Error(describeWorkflowBlocker(menuAmountBlocker));
      if (pendingQuantities(sheetPayloadRef.current).length) throw new Error(describeWorkflowBlocker("sheet_quantity_review_required"));
      try {
        await executeWorkflowMutation("bagging", (config) => apiClient.post(`/orders/${orderId}/workflow-v2/bagging`, undefined, config), adopt);
        adopt(() => setAmountFailure(null));
      } catch (err) {
        adopt(() => recordAmountFailure(err));
        throw err;
      }
    }, {
      successMessage: "出力確認を作成しました",
    });
    return runBagging(...args as Parameters<typeof runBagging>);
  }) as WorkflowRuntime["runBagging"];

  const invokeFinalConfirm = ((...args: any[]) => {
    const { router, orderId, workflow, leavingAfterConfirmRef, setDisplayEpoch, error, sheetPayloadRef, executeWorkflowMutation, menuAmountBlocker, menuAmountUnresolved, runAction } = runtime;
    const finalConfirm = () =>
    runAction(
      "Step4 final confirm",
      async ({ adopt, assertCurrent }) => {
        if (workflow?.state === "confirmed") {
          assertCurrent();
          await router.push("/orders");
          return;
        }
        if (menuAmountUnresolved) throw new Error(describeWorkflowBlocker(menuAmountBlocker));
        if (pendingQuantities(sheetPayloadRef.current).length) throw new Error(describeWorkflowBlocker("sheet_quantity_review_required"));
        leavingAfterConfirmRef.current = true;
        let confirmed = false;
        try {
          await executeWorkflowMutation("finalConfirm", (config) => apiClient.post(`/orders/${orderId}/workflow-v2/confirm`, {
            confirmed_by: "operator",
          }, config), adopt);
          confirmed = true;
          adopt(() => setAmountFailure(null));
          assertCurrent();
          if ((await router.push("/orders")) === false) {
            leavingAfterConfirmRef.current = false;
            adopt(() => setDisplayEpoch(epoch => epoch + 1));
          }
        } catch (error) {
          leavingAfterConfirmRef.current = false;
          if (!confirmed) adopt(() => recordAmountFailure(error));
          if (confirmed) adopt(() => setDisplayEpoch(epoch => epoch + 1));
          throw error;
        } finally {
          leavingAfterConfirmRef.current = false;
        }
      },
      {
        successMessage: "注文を確定しました",
        refreshAfter: false,
        replacesInput: true,
      },
    );
    return finalConfirm(...args as Parameters<typeof finalConfirm>);
  }) as WorkflowRuntime["finalConfirm"];

  const invokeExtractFilename = ((...args: any[]) => {
        const extractFilename = (contentDisposition?: string | null) => {
    if (!contentDisposition) return "";
    const utfMatch = contentDisposition.match(/filename\*=UTF-8''([^;]+)/i);
    const rawName = utfMatch?.[1] || contentDisposition.match(/filename="?([^";]+)"?/i)?.[1] || "";
    if (!rawName) return "";
    try {
      return decodeURIComponent(rawName);
    } catch {
      return rawName;
    }
  };
    return extractFilename(...args as Parameters<typeof extractFilename>);
  }) as WorkflowRuntime["extractFilename"];

  const invokeOpenOutput = ((...args: any[]) => {
    const { beginOutput, extractFilename } = runtime;
    const openOutput = async (path: string, label: string) => {
    const current=beginOutput("download");
    if (!current) return;
    const timestamp = new Date().toLocaleString("ja-JP");
    setDownloadMessage(`${label}のダウンロードを開始します。 (${timestamp})`);
    try {
      const res = await apiClient.get(path, { responseType: "blob" });
      if (!current()) return;
      const contentDisposition = res.headers?.["content-disposition"] || res.headers?.["Content-Disposition"];
      const filename = extractFilename(contentDisposition) || "output";
      const blob = res.data instanceof Blob ? res.data : new Blob([res.data]);
      const url = URL.createObjectURL(blob);
      const link = document.createElement("a");
      link.href = url;
      link.download = filename;
      link.style.display = "none";
      document.body.appendChild(link);
      link.click();
      link.remove();
      setTimeout(() => URL.revokeObjectURL(url), 10000);
      if (current()) setDownloadMessage(`${label}をダウンロードしました。 (${timestamp})`);
    } catch (err: any) {
      if (!current()) return;
      const status = err?.response?.status;
      const suffix = status ? ` (${status})` : "";
      setDownloadMessage(`${label}のダウンロードに失敗しました。${suffix}`);
    }
  };
    return openOutput(...args as Parameters<typeof openOutput>);
  }) as WorkflowRuntime["openOutput"];

  const invokeOpenHtmlOutput = ((...args: any[]) => {
    const { beginOutput, captureOutputPopup } = runtime;
    const openHtmlOutput = async (path: string, label: string) => {
    const current=beginOutput("download");
    if (!current) return;
    const timestamp = new Date().toLocaleString("ja-JP");
    setDownloadMessage(`${label}を開きます。 (${timestamp})`);
    let win:Window|null=null, popupOwner:ReturnType<typeof captureOutputPopup>|null=null;
    try {
      win=window.open("", "_blank");
      popupOwner=captureOutputPopup(win);
      const res = await apiClient.get(path, { responseType: "text", timeout: 0 });
      if (!current()) return;
      if (!win) {
        setDownloadMessage("ブラウザで新しいタブを許可してください。");
        return;
      }
      if (!popupOwner.current()) return;
      win.document.open();
      win.document.write(String(res.data || ""));
      win.document.close();
      if (current()) setDownloadMessage(`${label}を別タブで開きました。`);
    } catch (err: any) {
      if (!current()) return;
      const status = err?.response?.status;
      const suffix = status ? ` (${status})` : "";
      setDownloadMessage(`${label}を開けませんでした。${suffix}`);
    } finally {
      popupOwner?.release();
    }
  };
    return openHtmlOutput(...args as Parameters<typeof openHtmlOutput>);
  }) as WorkflowRuntime["openHtmlOutput"];

  const invokeLoadOutputPreview = ((...args: any[]) => {
    const { orderId, message, beginOutput, captureOutputPopup, outputPreviewLabels } = runtime;
    const loadOutputPreview = async (type: OutputPreviewType) => {
    if (!orderId) return;
    const current=beginOutput("preview");
    if (!current) return;
    setOutputPreviewLoading(true);
    setOutputPreview(null);
    setOutputPreviewMessage("プレビューを開いています...");
    let popup: Window | null = null;
    let popupOwner:ReturnType<typeof captureOutputPopup>|null=null;
    const escapeHtml = (value: string) => value
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
    const writePopupMessage = (title: string, message: string) => {
      if (!current() || !popupOwner?.current() || !popup) return;
      const safeTitle = escapeHtml(title);
      const safeMessage = escapeHtml(message);
      popup.document.open();
      popup.document.write(`<!doctype html>
<html lang="ja">
<head>
  <meta charset="utf-8" />
  <title>${safeTitle}</title>
  <style>
    body { background:#f3f1ea; color:#1f2a2a; font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif; margin:0; padding:20px; }
    .message { background:white; border:1px solid #d8d2c4; padding:16px; }
    h1 { font-size:18px; margin:0 0 12px; }
    p { margin:0; white-space:pre-wrap; }
  </style>
</head>
<body>
  <div class="message">
    <h1>${safeTitle}</h1>
    <p>${safeMessage}</p>
  </div>
</body>
</html>`);
      popup.document.close();
      if (current() && popupOwner.current()) popup.focus();
    };
    try {
      popup = window.open("", "_blank", "popup=yes,width=1180,height=840");
      popupOwner=captureOutputPopup(popup);
      if (popup && popupOwner.current()) {
        popup.document.title = `${outputPreviewLabels[type]} プレビュー`;
        popup.document.body.innerHTML = "<p>プレビューを読み込み中...</p>";
      }
      const res = await apiClient.get("/outputs/file-preview", {
        params: { order_id: orderId, type },
        responseType: "text",
      });
      if (!current()) return;
      if (popup) {
        if (!popupOwner.current()) return;
        popup.document.open();
        popup.document.write(String(res.data || ""));
        popup.document.close();
        if (current() && popupOwner.current()) popup.focus();
        if (current()) setOutputPreviewMessage("");
      } else {
        const blob = new Blob([String(res.data || "")], { type: "text/html;charset=utf-8" });
        const url = URL.createObjectURL(blob);
        const link = document.createElement("a");
        link.href = url;
        link.target = "_blank";
        link.rel = "noopener noreferrer";
        document.body.appendChild(link);
        link.click();
        link.remove();
        window.setTimeout(() => URL.revokeObjectURL(url), 10000);
        if (current()) setOutputPreviewMessage("");
      }
    } catch (err: any) {
      if (!current()) return;
      const status = err?.response?.status;
      let data=err?.response?.data;
      if (data instanceof Blob) {
        try { data=await data.text(); } catch { data=""; }
        if (!current()) return;
      }
      let detail = data?.detail || "";
      if (!detail && typeof data === "string") {
        try {
          detail = JSON.parse(data)?.detail || data;
        } catch {
          detail = data;
        }
      }
      detail = detail || err?.message || "";
      const suffix = status ? ` (${status})` : "";
      const message = `${outputPreviewLabels[type]}のプレビュー取得に失敗しました。${suffix}${detail ? `\n${detail}` : ""}`;
      writePopupMessage(`${outputPreviewLabels[type]} プレビュー`, message);
      if (current()) setOutputPreviewMessage(message);
    } finally {
      popupOwner?.release();
      if (current()) setOutputPreviewLoading(false);
    }
  };
    return loadOutputPreview(...args as Parameters<typeof loadOutputPreview>);
  }) as WorkflowRuntime["loadOutputPreview"];

  return { amountFailure, downloadMessage, setDownloadMessage, outputPreview, setOutputPreview, outputPreviewMessage, setOutputPreviewMessage, outputPreviewLoading, setOutputPreviewLoading, outputEditorSignature: invokeOutputEditorSignature, captureOutputInput: invokeCaptureOutputInput, ownsOutputInput: invokeOwnsOutputInput, retireOutput: invokeRetireOutput, beginOutput: invokeBeginOutput, ownsOutputPopup: invokeOwnsOutputPopup, captureOutputPopup: invokeCaptureOutputPopup, runBagging: invokeRunBagging, finalConfirm: invokeFinalConfirm, extractFilename: invokeExtractFilename, openOutput: invokeOpenOutput, openHtmlOutput: invokeOpenHtmlOutput, loadOutputPreview: invokeLoadOutputPreview };
}

export function useWorkflowOutputSource7(runtime: WorkflowRuntime) {
  const outputGenerationsRef = useRef({download:0, preview:0});
 return { outputGenerationsRef };
}

export function useWorkflowOutputSource8(runtime: WorkflowRuntime) {
 const { captureOutputInput } = runtime;
 const outputOwnersRef = useRef<Partial<Record<"download"|"preview",ReturnType<typeof captureOutputInput>>>>({});
 return { outputOwnersRef };
}

export function useWorkflowOutputEffect9(runtime: WorkflowRuntime) {
  const { outputOwnersRef, ownsOutputInput, retireOutput } = runtime;
  useEffect(() => {
    for (const group of ["download","preview"] as const) {
      const own=outputOwnersRef.current[group];
      if (own && !ownsOutputInput(own)) retireOutput(group);
    }
  });
}
