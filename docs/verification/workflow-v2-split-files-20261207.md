# Workflow V2 extraction

Base: `0b2e7d75bdc3e64994cbe40732514e234b864e78`
Branch: `phase3/workflow-v2-frontend`

Static checks: 112 exact page bindings; 38 source files parse; relative imports resolve; import DAG has no cycles; initialization order has no premature reads.
AST identity: all 61 top-level pure declarations, 139 controller arrow declarations and 21 effects preserved.
Source tests: all 10 requested scanners updated; assertion counts unchanged.
Not executed by instruction: tests, DOM probes, TypeScript type checking, build, push and deploy.

Residual validation: runtime bridge uses broad types for some derived values and handler results; integration type checks and all 12 DOM probes remain for the parent. Dialog portals use the main wrapper as their container to retain the scoped styles; browser confirmation remains.

| File | Lines |
|---|---:|
| [docs/verification/workflow-v2-split-files-20261207.md](/Users/mmorinag/Sawa/2025.12/worktrees/phase3-workflow-v2-frontend/docs/verification/workflow-v2-split-files-20261207.md) | 65 |
| [frontend/scripts/verify-workflow-v2-extraction.cjs](/Users/mmorinag/Sawa/2025.12/worktrees/phase3-workflow-v2-frontend/frontend/scripts/verify-workflow-v2-extraction.cjs) | 125 |
| [frontend/src/features/order-workflow/components/BaggingTable.tsx](/Users/mmorinag/Sawa/2025.12/worktrees/phase3-workflow-v2-frontend/frontend/src/features/order-workflow/components/BaggingTable.tsx) | 41 |
| [frontend/src/features/order-workflow/components/ContextPanel.tsx](/Users/mmorinag/Sawa/2025.12/worktrees/phase3-workflow-v2-frontend/frontend/src/features/order-workflow/components/ContextPanel.tsx) | 445 |
| [frontend/src/features/order-workflow/components/FacilityTemplateEditor.tsx](/Users/mmorinag/Sawa/2025.12/worktrees/phase3-workflow-v2-frontend/frontend/src/features/order-workflow/components/FacilityTemplateEditor.tsx) | 70 |
| [frontend/src/features/order-workflow/components/HeaderAxisPanel.tsx](/Users/mmorinag/Sawa/2025.12/worktrees/phase3-workflow-v2-frontend/frontend/src/features/order-workflow/components/HeaderAxisPanel.tsx) | 128 |
| [frontend/src/features/order-workflow/components/LineagePanel.tsx](/Users/mmorinag/Sawa/2025.12/worktrees/phase3-workflow-v2-frontend/frontend/src/features/order-workflow/components/LineagePanel.tsx) | 48 |
| [frontend/src/features/order-workflow/components/OcrResetDialog.tsx](/Users/mmorinag/Sawa/2025.12/worktrees/phase3-workflow-v2-frontend/frontend/src/features/order-workflow/components/OcrResetDialog.tsx) | 13 |
| [frontend/src/features/order-workflow/components/OcrSelectionPanel.tsx](/Users/mmorinag/Sawa/2025.12/worktrees/phase3-workflow-v2-frontend/frontend/src/features/order-workflow/components/OcrSelectionPanel.tsx) | 142 |
| [frontend/src/features/order-workflow/components/OrderWorkflowScreen.tsx](/Users/mmorinag/Sawa/2025.12/worktrees/phase3-workflow-v2-frontend/frontend/src/features/order-workflow/components/OrderWorkflowScreen.tsx) | 151 |
| [frontend/src/features/order-workflow/components/OrderWorkflowStyles.tsx](/Users/mmorinag/Sawa/2025.12/worktrees/phase3-workflow-v2-frontend/frontend/src/features/order-workflow/components/OrderWorkflowStyles.tsx) | 1709 |
| [frontend/src/features/order-workflow/components/OriginalPdfPanel.tsx](/Users/mmorinag/Sawa/2025.12/worktrees/phase3-workflow-v2-frontend/frontend/src/features/order-workflow/components/OriginalPdfPanel.tsx) | 21 |
| [frontend/src/features/order-workflow/components/OutputPanel.tsx](/Users/mmorinag/Sawa/2025.12/worktrees/phase3-workflow-v2-frontend/frontend/src/features/order-workflow/components/OutputPanel.tsx) | 173 |
| [frontend/src/features/order-workflow/components/QuadReviewPanel.tsx](/Users/mmorinag/Sawa/2025.12/worktrees/phase3-workflow-v2-frontend/frontend/src/features/order-workflow/components/QuadReviewPanel.tsx) | 154 |
| [frontend/src/features/order-workflow/components/RecognitionReviewDialog.tsx](/Users/mmorinag/Sawa/2025.12/worktrees/phase3-workflow-v2-frontend/frontend/src/features/order-workflow/components/RecognitionReviewDialog.tsx) | 43 |
| [frontend/src/features/order-workflow/components/RowAxisPanel.tsx](/Users/mmorinag/Sawa/2025.12/worktrees/phase3-workflow-v2-frontend/frontend/src/features/order-workflow/components/RowAxisPanel.tsx) | 150 |
| [frontend/src/features/order-workflow/components/SheetGrid.tsx](/Users/mmorinag/Sawa/2025.12/worktrees/phase3-workflow-v2-frontend/frontend/src/features/order-workflow/components/SheetGrid.tsx) | 116 |
| [frontend/src/features/order-workflow/components/SheetPanel.tsx](/Users/mmorinag/Sawa/2025.12/worktrees/phase3-workflow-v2-frontend/frontend/src/features/order-workflow/components/SheetPanel.tsx) | 148 |
| [frontend/src/features/order-workflow/components/SheetReviewOverlay.tsx](/Users/mmorinag/Sawa/2025.12/worktrees/phase3-workflow-v2-frontend/frontend/src/features/order-workflow/components/SheetReviewOverlay.tsx) | 153 |
| [frontend/src/features/order-workflow/components/SheetReviewTools.tsx](/Users/mmorinag/Sawa/2025.12/worktrees/phase3-workflow-v2-frontend/frontend/src/features/order-workflow/components/SheetReviewTools.tsx) | 231 |
| [frontend/src/features/order-workflow/components/WorkflowStatusPanel.tsx](/Users/mmorinag/Sawa/2025.12/worktrees/phase3-workflow-v2-frontend/frontend/src/features/order-workflow/components/WorkflowStatusPanel.tsx) | 131 |
| [frontend/src/features/order-workflow/components/WorkflowStepper.tsx](/Users/mmorinag/Sawa/2025.12/worktrees/phase3-workflow-v2-frontend/frontend/src/features/order-workflow/components/WorkflowStepper.tsx) | 21 |
| [frontend/src/features/order-workflow/constants.ts](/Users/mmorinag/Sawa/2025.12/worktrees/phase3-workflow-v2-frontend/frontend/src/features/order-workflow/constants.ts) | 93 |
| [frontend/src/features/order-workflow/helpers/anomaly.ts](/Users/mmorinag/Sawa/2025.12/worktrees/phase3-workflow-v2-frontend/frontend/src/features/order-workflow/helpers/anomaly.ts) | 85 |
| [frontend/src/features/order-workflow/helpers/facilityTemplate.ts](/Users/mmorinag/Sawa/2025.12/worktrees/phase3-workflow-v2-frontend/frontend/src/features/order-workflow/helpers/facilityTemplate.ts) | 174 |
| [frontend/src/features/order-workflow/helpers/formatting.ts](/Users/mmorinag/Sawa/2025.12/worktrees/phase3-workflow-v2-frontend/frontend/src/features/order-workflow/helpers/formatting.ts) | 231 |
| [frontend/src/features/order-workflow/helpers/overlay.ts](/Users/mmorinag/Sawa/2025.12/worktrees/phase3-workflow-v2-frontend/frontend/src/features/order-workflow/helpers/overlay.ts) | 20 |
| [frontend/src/features/order-workflow/helpers/sheet.ts](/Users/mmorinag/Sawa/2025.12/worktrees/phase3-workflow-v2-frontend/frontend/src/features/order-workflow/helpers/sheet.ts) | 124 |
| [frontend/src/features/order-workflow/hooks/useGeometryReview.ts](/Users/mmorinag/Sawa/2025.12/worktrees/phase3-workflow-v2-frontend/frontend/src/features/order-workflow/hooks/useGeometryReview.ts) | 594 |
| [frontend/src/features/order-workflow/hooks/useOrderWorkflow.ts](/Users/mmorinag/Sawa/2025.12/worktrees/phase3-workflow-v2-frontend/frontend/src/features/order-workflow/hooks/useOrderWorkflow.ts) | 996 |
| [frontend/src/features/order-workflow/hooks/useOrderWorkflowController.ts](/Users/mmorinag/Sawa/2025.12/worktrees/phase3-workflow-v2-frontend/frontend/src/features/order-workflow/hooks/useOrderWorkflowController.ts) | 1158 |
| [frontend/src/features/order-workflow/hooks/useRecognitionReview.ts](/Users/mmorinag/Sawa/2025.12/worktrees/phase3-workflow-v2-frontend/frontend/src/features/order-workflow/hooks/useRecognitionReview.ts) | 156 |
| [frontend/src/features/order-workflow/hooks/useWorkflowContext.ts](/Users/mmorinag/Sawa/2025.12/worktrees/phase3-workflow-v2-frontend/frontend/src/features/order-workflow/hooks/useWorkflowContext.ts) | 467 |
| [frontend/src/features/order-workflow/hooks/useWorkflowHistory.ts](/Users/mmorinag/Sawa/2025.12/worktrees/phase3-workflow-v2-frontend/frontend/src/features/order-workflow/hooks/useWorkflowHistory.ts) | 185 |
| [frontend/src/features/order-workflow/hooks/useWorkflowOutput.ts](/Users/mmorinag/Sawa/2025.12/worktrees/phase3-workflow-v2-frontend/frontend/src/features/order-workflow/hooks/useWorkflowOutput.ts) | 360 |
| [frontend/src/features/order-workflow/hooks/useWorkflowOwner.ts](/Users/mmorinag/Sawa/2025.12/worktrees/phase3-workflow-v2-frontend/frontend/src/features/order-workflow/hooks/useWorkflowOwner.ts) | 422 |
| [frontend/src/features/order-workflow/hooks/useWorkflowSheet.ts](/Users/mmorinag/Sawa/2025.12/worktrees/phase3-workflow-v2-frontend/frontend/src/features/order-workflow/hooks/useWorkflowSheet.ts) | 887 |
| [frontend/src/features/order-workflow/runtime.ts](/Users/mmorinag/Sawa/2025.12/worktrees/phase3-workflow-v2-frontend/frontend/src/features/order-workflow/runtime.ts) | 530 |
| [frontend/src/features/order-workflow/types.ts](/Users/mmorinag/Sawa/2025.12/worktrees/phase3-workflow-v2-frontend/frontend/src/features/order-workflow/types.ts) | 8 |
| [frontend/src/pages/orders/[id]/workflow-v2.tsx](/Users/mmorinag/Sawa/2025.12/worktrees/phase3-workflow-v2-frontend/frontend/src/pages/orders/[id]/workflow-v2.tsx) | 121 |
| [frontend/tests/config/ocr-resource-gate.test.mjs](/Users/mmorinag/Sawa/2025.12/worktrees/phase3-workflow-v2-frontend/frontend/tests/config/ocr-resource-gate.test.mjs) | 109 |
| [frontend/tests/config/saved-workflow-readonly.test.mjs](/Users/mmorinag/Sawa/2025.12/worktrees/phase3-workflow-v2-frontend/frontend/tests/config/saved-workflow-readonly.test.mjs) | 143 |
| [frontend/tests/facility-override-shape.test.cjs](/Users/mmorinag/Sawa/2025.12/worktrees/phase3-workflow-v2-frontend/frontend/tests/facility-override-shape.test.cjs) | 75 |
| [frontend/tests/fax-orientation-template.test.cjs](/Users/mmorinag/Sawa/2025.12/worktrees/phase3-workflow-v2-frontend/frontend/tests/fax-orientation-template.test.cjs) | 73 |
| [frontend/tests/h2-quad-owner.test.cjs](/Users/mmorinag/Sawa/2025.12/worktrees/phase3-workflow-v2-frontend/frontend/tests/h2-quad-owner.test.cjs) | 559 |
| [frontend/tests/helpers/order-workflow-source.cjs](/Users/mmorinag/Sawa/2025.12/worktrees/phase3-workflow-v2-frontend/frontend/tests/helpers/order-workflow-source.cjs) | 14 |
| [frontend/tests/ocr-recognition-recovery.test.cjs](/Users/mmorinag/Sawa/2025.12/worktrees/phase3-workflow-v2-frontend/frontend/tests/ocr-recognition-recovery.test.cjs) | 68 |
| [frontend/tests/ocr-row-recovery.test.cjs](/Users/mmorinag/Sawa/2025.12/worktrees/phase3-workflow-v2-frontend/frontend/tests/ocr-row-recovery.test.cjs) | 113 |
| [frontend/tests/order-facility-read.test.cjs](/Users/mmorinag/Sawa/2025.12/worktrees/phase3-workflow-v2-frontend/frontend/tests/order-facility-read.test.cjs) | 120 |
| [frontend/tests/workflow-controls-source.test.cjs](/Users/mmorinag/Sawa/2025.12/worktrees/phase3-workflow-v2-frontend/frontend/tests/workflow-controls-source.test.cjs) | 277 |
| [frontend/tests/workflow-demand-read-contract.test.cjs](/Users/mmorinag/Sawa/2025.12/worktrees/phase3-workflow-v2-frontend/frontend/tests/workflow-demand-read-contract.test.cjs) | 383 |
