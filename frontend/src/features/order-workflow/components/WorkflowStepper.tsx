import { Button, Checkbox, Dialog, DialogActions, DialogContent, DialogTitle, Input, NativeSelect, TextField } from "@mui/material";

import type { OrderWorkflowController } from "../types";


export function WorkflowStepper({ visibleStep, setVisibleStep, stepLabels }: Pick<OrderWorkflowController,
  "visibleStep" | "setVisibleStep" | "stepLabels">) {
  return (<nav className="step-nav" aria-label="workflow steps">
        {stepLabels.map((item) => (
          <Button
            key={item.step}
            className={(`step-nav-btn ${visibleStep === item.step ? "active" : ""}`) + " workflow-ordinary-control"}
            type="button"
            onClick={() => setVisibleStep(item.step)}
          >
            <span>Step{item.step}</span>
            <strong>{item.label}</strong>
          </Button>
        ))}
      </nav>);
}
