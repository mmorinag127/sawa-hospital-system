import { useEffect } from "react";
import { useNavigationBoundary } from "../components/NavigationBoundary";
import { hasActiveSessionAuthHeader } from "../services/apiClient";

type Options = { dirty: boolean; isDirty: () => boolean };

const confirmDiscard = () => window.confirm("未保存の変更を破棄して移動しますか？");

export function useMenuMasterLeaveGuard({ dirty, isDirty }: Options) {
  const boundary = useNavigationBoundary();

  useEffect(() => {
    return boundary.register({
      active: () => hasActiveSessionAuthHeader() && isDirty(),
      allow: url => {
        const path = new URL(url, window.location.origin).pathname;
        const sameScreen = path === "/menu-masters" || path === "/hospital/menu-masters";
        return !hasActiveSessionAuthHeader() || sameScreen || !isDirty() || confirmDiscard();
      },
    });
  }, [boundary, dirty, isDirty]);
}
