import type { useOrderWorkflowController } from "./hooks/useOrderWorkflowController";

type Screen = ReturnType<typeof useOrderWorkflowController>;
type Panel = "workflowStepper" | "quadReviewPanel" | "headerAxisPanel" | "rowAxisPanel" | "ocrSelectionPanel" | "workflowStatusPanel" | "contextPanel" | "sheetPanel" | "outputPanel";
export type WorkflowScreenProps = { controller: Screen };
export type WorkflowPanelProps<K extends Panel> = { controller: Screen[K] };

// Shared leaf components use Pick to declare just the values they render.
export type OrderWorkflowController = Omit<Screen, Panel> & Screen["workflowStatusPanel"]
  & Screen["contextPanel"] & Screen["sheetPanel"] & Screen["outputPanel"]
  & Screen["workflowStepper"] & Screen["quadReviewPanel"] & Screen["headerAxisPanel"] & Screen["rowAxisPanel"] & Screen["ocrSelectionPanel"];
