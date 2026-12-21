import { useOrderWorkflowController } from "../../../features/order-workflow/hooks/useOrderWorkflowController";
import { OrderWorkflowScreen } from "../../../features/order-workflow/components/OrderWorkflowScreen";

export default function OrderWorkflowV2Page() {
  const controller = useOrderWorkflowController();
  return <OrderWorkflowScreen controller={controller} />;
}
