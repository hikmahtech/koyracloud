import { useEffect } from "react";
import { Routes, Route, Link, useNavigate } from "react-router-dom";
import { useQuery } from "@tanstack/react-query";
import { getMe, logout } from "./api";
import { Logo, ThemeToggle } from "./components/Chrome.jsx";
import Landing from "./pages/Landing.jsx";
import AppsList from "./pages/AppsList.jsx";
import NewApp from "./pages/NewApp.jsx";
import AppDetail from "./pages/AppDetail.jsx";
import Team from "./pages/Team.jsx";

function AppShell({ me, children }) {
  const nav = useNavigate();
  return (
    <div className="grid-bg min-h-screen">
      <header className="border-b border-[var(--color-line)] bg-[var(--color-nav)] backdrop-blur sticky top-0 z-30">
        <div className="max-w-6xl mx-auto px-4 sm:px-6 min-h-16 py-2 flex items-center justify-between gap-x-3 gap-y-2 flex-wrap">
          <Link to="/" className="text-[var(--color-fg)] no-underline"><Logo /></Link>
          <div className="flex items-center gap-3 sm:gap-6 text-sm whitespace-nowrap">
            <Link to="/docs" className="text-[var(--color-muted)] hover:text-[var(--color-fg)] no-underline">Docs</Link>
            {me.is_admin && (
              <Link to="/team" className="text-[var(--color-muted)] hover:text-[var(--color-fg)] no-underline">Team</Link>
            )}
            <ThemeToggle />
            {/* A phone header has no room for these two; the Apps page has its own New App button. */}
            <span className="hidden sm:inline"><Link to="/apps/new" className="btn btn-primary">New App</Link></span>
            <div className="hidden sm:flex items-center gap-2 mono text-xs text-[var(--color-muted)]">
              <span className="dot" style={{ background: "var(--color-acid)" }} />@{me.login}
            </div>
            <button onClick={async () => { await logout(); nav(0); }}
                    className="text-[var(--color-muted)] hover:text-[var(--color-fg)] linkbtn text-sm">
              Sign out
            </button>
          </div>
        </div>
      </header>
      <main className="max-w-6xl mx-auto px-4 sm:px-6 py-8 sm:py-10">{children}</main>
    </div>
  );
}

// The marketing pages carry the GA tag (prerender.js); the dashboard must send it
// nothing (#132). A signed-in browser is flagged so the tag skips `config` on its
// next page load, and ga-disable stops hits from a tag already running on this
// one (a first sign-in lands on "/", or a client-side hop from /docs).
function markSignedIn(signedIn) {
  try {
    if (signedIn) localStorage.setItem("koyra_signed_in", "1");
    else localStorage.removeItem("koyra_signed_in");
  } catch { /* storage blocked: the ga-disable below still applies */ }
  if (signedIn && window.koyraGA) window[`ga-disable-${window.koyraGA}`] = true;
}

export default function Dashboard() {
  const { data: me, isLoading, isError } = useQuery({ queryKey: ["me"], queryFn: getMe });
  useEffect(() => {
    if (!isLoading) markSignedIn(!isError && !!me);
  }, [isLoading, isError, me]);

  if (isLoading)
    return <div className="grid-bg min-h-screen flex items-center justify-center mono text-[var(--color-muted)]">loading…</div>;
  if (isError || !me) return <Landing />;

  return (
    <AppShell me={me}>
      <Routes>
        <Route path="/" element={<AppsList />} />
        <Route path="/apps/new" element={<NewApp />} />
        <Route path="/apps/:id" element={<AppDetail />} />
        <Route path="/team" element={<Team />} />
        <Route path="*" element={
          <p className="text-sm text-[var(--color-muted)]">
            Nothing lives at this address. <Link to="/" className="text-acid">Back to your apps</Link>
          </p>
        } />
      </Routes>
    </AppShell>
  );
}
