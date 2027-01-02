import { useRouter } from "next/router";
import { useEffect, useState, useSyncExternalStore } from "react";
import { Box, Button, TextField } from "@mui/material";
import { SawaProvider } from "@sawa/ui";

import TopNav from "../../components/TopNav";
import { apiClient, hasActiveSessionAuthHeader } from "../../services/apiClient";
import { browserSessionKey, subscribeBrowserSession } from "../../services/browserSession";
import { useMenuInputOwner } from "../../hooks/useMenuInputOwner";

function MonthlyMenuIndexScreen({ authenticated }: { authenticated: boolean }) {
  const router = useRouter();
  const owner = useMenuInputOwner(router.asPath);
  const [message, setMessage] = useState("最新の月次メニューを確認中です。");
  const [attempt, retry] = useState(0);
  const [month, setMonth] = useState("");

  useEffect(() => {
    let cancelled = false;
    const controller = new AbortController();
    setMessage("最新の月次メニューを確認中です。");

    const loadLatest = async (tries = 0): Promise<void> => {
      if (!authenticated) return;
      const auth = browserSessionKey();
      const current = owner.capture("latest");
      try {
        const res = await apiClient.get("/monthly-menus/latest", {params: {identity_only: true}, signal:controller.signal});
        const monthId = String(res.data?.menu?.id || "").trim();
        if (!monthId) {
          throw new Error("missing_month_id");
        }
        if (!cancelled && current() && auth === browserSessionKey() && hasActiveSessionAuthHeader()) {
          router.replace(`/menus/${monthId}`);
        }
      } catch (err: any) {
        if (cancelled || !current() || auth !== browserSessionKey() || !hasActiveSessionAuthHeader()) return;
        const status = err?.response?.status;
        if ([429, 502, 503, 504].includes(status) && tries < 2) {
          setMessage("アクセスが集中しています。自動で再試行します。");
          await new Promise(resolve => setTimeout(resolve, 1000 * (tries + 1)));
          if (!cancelled && current() && auth === browserSessionKey() && hasActiveSessionAuthHeader()) await loadLatest(tries + 1);
          return;
        }
        if (status === 403) {
          setMessage("権限がありません。月次メニューの操作にはユーザー2以上の権限が必要です。");
        } else if (status === 404) {
          setMessage("月次メニューがまだ登録されていません。");
        } else {
          setMessage("最新月を取得できませんでした。再読み込みするか、対象月を指定してください。");
        }
      }
    };

    loadLatest();
    return () => {
      cancelled = true;
      controller.abort();
    };
  }, [router.isReady, authenticated, attempt]);

  if (!authenticated) return <Box sx={{ p: 3 }}>ログインを確認しています。</Box>;

  return (
    <main className="page">
      <header className="hero">
        <div>
          <p className="eyebrow">Monthly Menu</p>
          <h1>月次メニュー</h1>

        </div>
        <TopNav />
      </header>

      <section className="panel">
        <p role="status">{message}</p>
        {message.includes("再読み込み") && <Button onClick={()=>retry(n=>n+1)}>再読み込み</Button>}
        <TextField type="month" label="対象月" value={month} onChange={(event) => { owner.changed(); setMonth(event.target.value); }} slotProps={{ inputLabel: { shrink: true } }} />
        <Button disabled={!/^\d{4}-(0[1-9]|1[0-2])$/.test(month)} onClick={() => void router.push(`/menus/${month}`)}>対象月を開く</Button>
      </section>

      <style jsx>{`
        :global(body) {
          background: radial-gradient(circle at top left, #f8f4ea, #f4f7f6 40%, #eef1f0 100%);
          color: #1f2a2a;
          font-family: -apple-system, BlinkMacSystemFont, "Hiragino Sans", "Yu Gothic", "Meiryo", sans-serif;
        }

        :global(*) {
          box-sizing: border-box;
        }

        :global(a) {
          color: inherit;
          text-decoration: none;
        }

        .page {
          min-height: 100vh;
          padding: 48px 6vw 80px;
        }

        .hero {
          display: flex;
          flex-wrap: wrap;
          justify-content: space-between;
          gap: 24px;
          align-items: center;
          margin-bottom: 32px;
        }

        .eyebrow {
          letter-spacing: 0.12em;
          text-transform: uppercase;
          font-size: 12px;
          color: #5f7b74;
          margin-bottom: 8px;
        }

        h1 {
          font-size: clamp(26px, 4vw, 36px);
          margin: 0 0 12px;
        }

        .subtle {
          color: #51615c;
          margin: 0;
        }

        .panel {
          background: #ffffff;
          border-radius: 18px;
          padding: 24px;
          border: 1px solid rgba(25, 32, 30, 0.08);
          box-shadow: 0 12px 26px rgba(27, 35, 33, 0.06);
        }
      `}</style>
    </main>
  );
}

export default function MonthlyMenuIndexPage() {
  const sessionKey = useSyncExternalStore(subscribeBrowserSession, browserSessionKey, () => "server");
  const authenticated = useSyncExternalStore(subscribeBrowserSession, hasActiveSessionAuthHeader, () => false);
  return <SawaProvider sessionKey={`hospital-monthly-menu-index:${sessionKey}`}><MonthlyMenuIndexScreen key={`${sessionKey}:${authenticated}`} authenticated={authenticated} /></SawaProvider>;
}
