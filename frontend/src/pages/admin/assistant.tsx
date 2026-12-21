import { useCurrentUserRole } from "../../hooks/useCurrentUserRole";
import { AssistantScreen } from "../assistant";

export default function AssistantAdminPage() {
  const { isAdmin, loading } = useCurrentUserRole();
  if (loading) return <p role="status">管理者権限を確認しています。</p>;
  if (!isAdmin) return <p role="alert">管理者アカウントでログインしてください。</p>;
  return <AssistantScreen adminView />;
}
