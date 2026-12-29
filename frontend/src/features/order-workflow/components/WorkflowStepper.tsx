import { Button, Checkbox, Dialog, DialogActions, DialogContent, DialogTitle, Input, NativeSelect, TextField } from "@mui/material";

import type { OrderWorkflowController } from "../types";


export function WorkflowStepper({ visibleStep, setVisibleStep, stepLabels }: Pick<OrderWorkflowController,
  "visibleStep" | "setVisibleStep" | "stepLabels">) {
  return (<nav className="step-nav" aria-label="workflow steps">
        {stepLabels.map((item, index) => (
          <Button
            key={item.step}
            aria-current={(visibleStep < 2 ? 0 : visibleStep < 4 ? 1 : 2) === index ? "step" : undefined}
            className={(`step-nav-btn ${(visibleStep < 2 ? 0 : visibleStep < 4 ? 1 : 2) === index ? "active" : ""}`) + " workflow-ordinary-control"}
            type="button"
            onClick={() => setVisibleStep(item.step)}
          >
            <span>Step{index + 1}</span>
            <strong>{item.label}</strong>
          </Button>
        ))}
      </nav>);
}
