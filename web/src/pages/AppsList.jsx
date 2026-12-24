import { Link } from "react-router-dom";
import { useQuery } from "@tanstack/react-query";
import { listApps, getAppsStatus } from "../api";
import { LoadError } from "../components/Errors.jsx";
import Time from "../components/Time.jsx";

const STATUS = {
  live: ["var(--color-acid)", "live"],
  failed: ["var(--color-danger)", "failed"],
  building: ["#febc2e", "building"],
  deploying: ["#febc2e", "deploying"],
  pending: ["#8a909c", "pending"],
  rolled_back: ["#b69cff", "rolled back"],
  superseded: ["#5a6070", "superseded"],
};

export function StatusBadge({ status }) {
  const [color, label] = STATUS[status] || ["#5a6070", status || "never deployed"];
  return (
    <span className="inline-flex items-center gap-2 mono text-xs text-[var(--color-muted)]">
      <span className="dot" style={{ background: color, boxShadow: `0 0 8px ${color}66` }} />
      {label}
    </span>
  );
}

export function RunningDot({ st }) {
  if (!st)
    return <span className="mono text-xs text-[var(--color-muted)]" title="The state of this app could not be read">unknown</span>;
  if (!st.exists)
    return <span className="mono text-xs text-[var(--color-muted)]">offline</span>;
  const healthy = st.running >= st.desired && st.desired > 0;
  const c = healthy ? "var(--color-acid)" : st.running > 0 ? "#febc2e" : "var(--color-danger)";
  return (
    <span className="inline-flex items-center gap-2 mono text-xs text-[var(--color-muted)]" title="live replicas">
      <span className="dot" style={{ background: c, boxShadow: `0 0 8px ${c}66` }} />
      {st.running}/{st.desired}
    </span>
  );
}

export default function AppsList() {
  const appsQ = useQuery({ queryKey: ["apps"], queryFn: listApps });
  const { data: apps = [], isLoading } = appsQ;
  const statusQ = useQuery({
    queryKey: ["apps-status"], queryFn: getAppsStatus, refetchInterval: 30000,
  });
  // After a failed refresh the old answer is not the state of now.
  const status = (!statusQ.isError && statusQ.data) || {};

  if (isLoading) return <p className="mono text-[var(--color-muted)]">loading apps…</p>;

  return (
    <div>
      <div className="flex items-end justify-between gap-3 mb-7">
        <div>
          <div className="eyebrow">Dashboard</div>
          <h1 className="font-display text-3xl mt-2">Apps</h1>
        </div>
        <Link to="/apps/new" className="btn btn-ghost">+ New App</Link>
      </div>

      {appsQ.isError && <div className="mb-3"><LoadError query={appsQ} what="your apps" /></div>}
      {!appsQ.data ? null : apps.length === 0 ? (
        <div className="card p-16 text-center">
          <p className="text-[var(--color-muted)] mb-5">No apps yet. Connect a repo with a <span className="mono text-acid">.paas/app.yaml</span>.</p>
          <Link to="/apps/new" className="btn btn-primary">Connect your first repo →</Link>
        </div>
      ) : (
        <div className="grid gap-3">
          {apps.map((app) => (
            <Link key={app.id} to={`/apps/${app.id}`}
                  className="card p-5 min-w-0 flex items-center justify-between flex-wrap gap-x-5 gap-y-2 hover:border-[var(--color-line-strong)] transition no-underline text-[var(--color-fg)]">
              <div className="min-w-0">
                <div className="font-display text-lg break-words">{app.name}</div>
                {app.primary_host ? (
                  <div className="mono text-xs text-[var(--color-muted)] mt-1 truncate">{app.primary_host}</div>
                ) : (
                  <div className="mono text-xs text-[var(--color-muted)] mt-1 truncate">{app.repo_url}</div>
                )}
              </div>
              <div className="flex items-center gap-5 shrink-0">
                {app.last_deployed_at && (
                  <span className="mono text-xs text-[var(--color-muted)] hidden sm:inline">
                    deployed <Time value={app.last_deployed_at} ago />
                  </span>
                )}
                <span className="mono text-xs text-[var(--color-muted)] hidden sm:inline">{app.branch}</span>
                {!statusQ.isLoading && <RunningDot st={status[String(app.id)]} />}
                <StatusBadge status={app.latest_status} />
              </div>
            </Link>
          ))}
        </div>
      )}
    </div>
  );
}
