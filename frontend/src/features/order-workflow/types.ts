import type { useOrderWorkflowController } from "./hooks/useOrderWorkflowController";

export type OrderWorkflowController = ReturnType<typeof useOrderWorkflowController>;
export type WorkflowPanelProps = { controller: OrderWorkflowController };

export type WorkflowViewModel = Pick<OrderWorkflowController,
  "workflow" | "visibleStep" | "commonJobStatus" | "sheetPayload" | "inspection" | "ocrResults"
>;
