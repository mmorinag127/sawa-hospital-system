import { useEffect, useState } from "react";
import { establishServerSession } from "../../services/apiClient";

export default function AuthHandoffPage() {
  const [message, setMessage] = useState("ログイン情報を確認しています…");
  useEffect(() => {
    const controller = new AbortController();
    void establishServerSession(controller.signal).then(() => window.location.replace("/"))
      .catch(() => { if (!controller.signal.aborted) setMessage("統合ポータルからログインし直してください。"); });
    return () => controller.abort();
  }, []);
  return <main className="page"><h1>病院注文を開いています</h1><p role="status">{message}</p></main>;
}
