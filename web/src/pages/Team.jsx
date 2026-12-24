import { useState } from "react";
import { Link } from "react-router-dom";
import { useQuery, useMutation, useQueryClient } from "@tanstack/react-query";
import {
  listAllowedUsers, addAllowedUser, removeAllowedUser,
  listApiTokens, createApiToken, revokeApiToken, setTokenExpiry, listApps, listTokenEvents,
} from "../api";
import Time from "../components/Time.jsx";
import { MutError, LoadError } from "../components/Errors.jsx";

export default function Team() {
  const qc = useQueryClient();
  const q = useQuery({ queryKey: ["allowed-users"], queryFn: listAllowedUsers });
  const { data, isLoading, isError } = q;
  const [login, setLogin] = useState("");
  const inval = () => qc.invalidateQueries({ queryKey: ["allowed-users"] });
  const addMut = useMutation({ mutationFn: () => addAllowedUser(login), onSuccess: () => { setLogin(""); inval(); } });
  const delMut = useMutation({ mutationFn: (l) => removeAllowedUser(l), onSuccess: inval });

  if (isLoading) return <p className="mono text-[var(--color-muted)]">loading…</p>;
  if (isError) return q.error?.response?.status === 403
    ? <p className="text-[var(--color-danger)]">Admins only.</p>
    : <LoadError query={q} what="the team" />;

  return (
    <div className="max-w-2xl">
      <Link to="/" className="mono text-xs text-[var(--color-muted)] hover:text-[var(--color-fg)] no-underline">← apps</Link>
      <div className="eyebrow mt-4">Access</div>
      <h1 className="font-display text-3xl mt-2 mb-1">Team</h1>
      <p className="text-sm text-[var(--color-muted)] mb-8">
        Anyone allowed here can sign in and deploy apps — which run code on your swarm.
        Invite only people you trust. <span className="text-[var(--color-fg)]">Admins see and
        manage every app; invited members only see the apps they create.</span> To give a
        teammate their own private workspace, invite them as a member below — don't add them
        to <span className="text-acid mono">KOYRA_ALLOWED_LOGINS</span>.
      </p>

      {/* Admins */}
      <section className="mb-8">
        <div className="flex items-center gap-2 mb-3">
          <h2 className="font-display text-lg">Admins</h2>
          <span className="mono text-[10px] text-acid border border-[var(--color-line)] rounded px-1.5 py-0.5">ENV · MANAGE ACCESS</span>
        </div>
        <div className="card divide-y divide-[var(--color-line)]">
          {(data.admins || []).map((a) => (
            <div key={a} className="flex items-center justify-between px-4 py-3">
              <span className="mono text-sm">@{a}</span>
              <span className="mono text-xs text-[var(--color-muted)]">admin</span>
            </div>
          ))}
          {(data.admins || []).length === 0 && <div className="px-4 py-3 mono text-sm text-[var(--color-muted)]">None configured.</div>}
        </div>
        <p className="mono text-[11px] text-[var(--color-muted)] mt-2">
          Admins come from <span className="text-acid">KOYRA_ALLOWED_LOGINS</span> and can't be
          changed here. They see and manage <span className="text-[var(--color-fg)]">every</span> app.
        </p>
      </section>

      {/* Invited members */}
      <section>
        <h2 className="font-display text-lg mb-3">Invited members</h2>
        <div className="card divide-y divide-[var(--color-line)]">
          {(data.members || []).map((m) => (
            <div key={m.login} className="flex items-center justify-between px-4 py-3">
              <span className="mono text-sm">@{m.login}</span>
              <div className="flex items-center gap-3">
                {m.added_by && <span className="mono text-xs text-[var(--color-muted)]">invited by @{m.added_by}</span>}
                <button onClick={() => { if (confirm(`Remove @${m.login}? They can no longer sign in to this instance.`)) delMut.mutate(m.login); }}
                        className="text-xs text-[var(--color-danger)] hover:underline linkbtn">remove</button>
              </div>
            </div>
          ))}
          {(data.members || []).length === 0 && <div className="px-4 py-3 mono text-sm text-[var(--color-muted)]">No invited members yet.</div>}
        </div>
        <p className="mono text-[11px] text-[var(--color-muted)] mt-2">
          Members get a private workspace: they only see and manage the apps they create, never each other's.
        </p>
        <form onSubmit={(e) => { e.preventDefault(); addMut.mutate(); }} className="flex gap-2 mt-4">
          <input aria-label="GitHub login" value={login} onChange={(e) => setLogin(e.target.value)} placeholder="github-login" className="input mono" />
          <button disabled={!login || addMut.isPending} className="btn btn-primary shrink-0">Invite</button>
        </form>
        <MutError mut={addMut} fallback="Invite failed" className="text-sm mt-2" />
        <MutError mut={delMut} fallback="Member was not removed" className="text-sm mt-2" />
      </section>

      <ApiTokens />
    </div>
  );
}

// Service tokens for scripts (Authorization: Bearer <token>). An admin token acts
// as the admin who made it; a read token can only look at apps and their logs.
// The server shows a token's value once, at creation.
const NEW_TOKEN = { name: "", scope: "", days: "", limited: false, appIds: [] };

const EXPIRIES = [["", "no expiry"], ["7", "7 days"], ["30", "30 days"], ["90", "90 days"], ["365", "1 year"]];
const expiryOptions = EXPIRIES.map(([v, label]) => <option key={v} value={v}>{label}</option>);

export function ApiTokens() {
  const qc = useQueryClient();
  const q = useQuery({ queryKey: ["api-tokens"], queryFn: listApiTokens });
  const tokens = q.data || [];
  const appsQ = useQuery({ queryKey: ["apps"], queryFn: listApps });
  const [form, setForm] = useState(NEW_TOKEN);
  const set = (patch) => setForm((f) => ({ ...f, ...patch }));
  const read = form.scope === "read";
  const limited = read && form.limited;
  const [created, setCreated] = useState(null);
  const inval = () => qc.invalidateQueries({ queryKey: ["api-tokens"] });
  const addMut = useMutation({
    mutationFn: () => createApiToken({
      name: form.name, scope: form.scope,
      expires_in_days: form.days ? Number(form.days) : null,
      app_ids: limited ? form.appIds : null,
    }),
    onSuccess: (t) => { setForm(NEW_TOKEN); setCreated(t); inval(); },
  });
  const revokeMut = useMutation({ mutationFn: (id) => revokeApiToken(id), onSuccess: inval });
  const expiryMut = useMutation({ mutationFn: ({ id, days }) => setTokenExpiry(id, days), onSuccess: inval });
  const changeExpiry = (t, days) => {
    const when = days ? `make it stop working ${days} days from now` : "never let it expire";
    const back = t.expires_at && new Date(t.expires_at) <= new Date()
      ? " It has expired: this makes it work again." : "";
    if (confirm(`Change token ${t.name}: ${when}?${back}`)) expiryMut.mutate({ id: t.id, days: days ? Number(days) : null });
  };

  return (
    <section className="mt-8">
      <h2 className="font-display text-lg mb-3">API tokens</h2>
      {created && (
        <div className="card px-4 py-3 mb-3">
          <p className="text-sm mb-2">
            Token <span className="mono">{created.name}</span> — copy it now, it won't be shown again:
          </p>
          <code className="mono text-xs break-all text-acid">{created.token}</code>
          <div className="mt-2">
            <button onClick={() => setCreated(null)} className="text-xs hover:underline linkbtn">done</button>
          </div>
        </div>
      )}
      <div className="card divide-y divide-[var(--color-line)]">
        {tokens.map((t) => (
          <div key={t.id} className="flex items-center justify-between flex-wrap gap-x-3 gap-y-1 px-4 py-3">
            <div className="flex items-center gap-2 flex-wrap">
              <span className={`mono text-sm ${t.revoked_at ? "line-through text-[var(--color-muted)]" : ""}`}>{t.name}</span>
              <span className="mono text-[10px] text-acid border border-[var(--color-line)] rounded px-1.5 py-0.5">{(t.scope || "no scope").toUpperCase()}</span>
              {t.app_ids && <span className="mono text-xs text-[var(--color-muted)]">{t.app_ids.length} app{t.app_ids.length === 1 ? "" : "s"} only</span>}
            </div>
            <div className="flex items-center gap-3 flex-wrap">
              {!t.revoked_at && (
                <span className="mono text-xs text-[var(--color-muted)]">
                  {t.expires_at ? <>{new Date(t.expires_at) <= new Date() ? "expired" : "expires"} <Time value={t.expires_at} /></> : "no expiry"}
                </span>
              )}
              <span className="mono text-xs text-[var(--color-muted)]">
                by @{t.created_by} · {t.last_used_at ? <>used <Time value={t.last_used_at} ago /></> : "never used"}
              </span>
              {t.revoked_at
                ? <span className="mono text-xs text-[var(--color-muted)]">revoked</span>
                : <>
                  <select aria-label={`Change expiry of ${t.name}`} value="change" disabled={expiryMut.isPending}
                          onChange={(e) => changeExpiry(t, e.target.value)} className="input mono text-xs !w-auto">
                    <option value="change" disabled>change expiry…</option>
                    {expiryOptions}
                  </select>
                  <button onClick={() => { if (confirm(`Revoke token ${t.name}? Scripts that use it stop working. This cannot be undone.`)) revokeMut.mutate(t.id); }}
                          className="text-xs text-[var(--color-danger)] hover:underline linkbtn">revoke</button>
                </>}
            </div>
          </div>
        ))}
        {q.isSuccess && tokens.length === 0 && <div className="px-4 py-3 mono text-sm text-[var(--color-muted)]">No tokens yet.</div>}
      </div>
      {q.isError && <div className="mt-2"><LoadError query={q} what="API tokens" /></div>}
      <MutError mut={revokeMut} fallback="Token was not revoked" className="text-sm mt-2" />
      <MutError mut={expiryMut} fallback="Expiry was not changed" className="text-sm mt-2" />
      <p className="mono text-[11px] text-[var(--color-muted)] mt-2">
        For scripts: send <span className="text-acid">Authorization: Bearer &lt;token&gt;</span>. An <span className="text-[var(--color-fg)]">admin</span> token
        can do everything you can. A <span className="text-[var(--color-fg)]">read</span> token sees apps, deploys and logs; it
        cannot change anything or read env values. Logs can still hold private text. Every token stops
        when revoked, or when the admin who made it leaves KOYRA_ALLOWED_LOGINS.
      </p>
      <form onSubmit={(e) => { e.preventDefault(); addMut.mutate(); }} className="space-y-3 mt-4">
        <div className="flex gap-2 flex-wrap">
          <input aria-label="Token name" value={form.name} onChange={(e) => set({ name: e.target.value })} placeholder="token-name" className="input mono flex-1 min-w-40" />
          <select aria-label="Token scope" value={form.scope} className="input mono !w-auto"
                  onChange={(e) => set({ scope: e.target.value })}>
            <option value="" disabled>scope…</option>
            <option value="read">read</option>
            <option value="admin">admin</option>
          </select>
          <select aria-label="Token expiry" value={form.days} onChange={(e) => set({ days: e.target.value })} className="input mono !w-auto">
            {expiryOptions}
          </select>
          <button disabled={!form.name || !form.scope || (limited && !form.appIds.length) || addMut.isPending}
                  className="btn btn-primary shrink-0">Create token</button>
        </div>
        {read && (
          <label className="flex items-center gap-2.5 text-sm cursor-pointer select-none">
            <input type="checkbox" checked={form.limited} onChange={(e) => set({ limited: e.target.checked })} className="accent-[var(--color-acid)]" />
            <span className="text-[var(--color-muted)]">Only some apps</span>
          </label>
        )}
        {limited && (
          <div className="card px-4 py-3 flex flex-wrap gap-x-5 gap-y-2">
            {(appsQ.data || []).map((a) => (
              <label key={a.id} className="flex items-center gap-2 mono text-xs cursor-pointer select-none">
                <input type="checkbox" checked={form.appIds.includes(a.id)} className="accent-[var(--color-acid)]"
                       onChange={(e) => set({ appIds: e.target.checked ? [...form.appIds, a.id] : form.appIds.filter((x) => x !== a.id) })} />
                {a.name}
              </label>
            ))}
            {appsQ.isError && <LoadError query={appsQ} what="apps" />}
            {appsQ.isSuccess && !appsQ.data.length && <span className="mono text-xs text-[var(--color-muted)]">No apps yet.</span>}
          </div>
        )}
      </form>
      <MutError mut={addMut} fallback="Token was not created" className="text-sm mt-2" />
      <TokenEvents />
    </section>
  );
}

// Refused calls and writes. A refused call from a read token is a bug or an attack.
function TokenEvents() {
  const q = useQuery({ queryKey: ["token-events"], queryFn: listTokenEvents });
  if (q.isError) return <div className="mt-6"><LoadError query={q} what="token activity" /></div>;
  if (!q.data) return null;
  const { refused, last_refused_at, events } = q.data;
  return (
    <div className="mt-6">
      <h3 className="font-display text-base mb-1">Token activity</h3>
      <p className={`text-sm mb-3 ${refused ? "text-[var(--color-danger)]" : "text-[var(--color-muted)]"}`}>
        {refused ? <>{refused} refused call{refused === 1 ? "" : "s"}, last <Time value={last_refused_at} ago /></> : "No refused calls."}
      </p>
      {events.length > 0 && (
        <details className="card px-4 py-3">
          <summary className="text-sm cursor-pointer">Refused calls and writes (newest {events.length})</summary>
          <div className="divide-y divide-[var(--color-line)] mt-2">
            {events.map((e) => (
              <div key={e.id} className="py-2 mono text-xs flex flex-wrap gap-x-3 gap-y-1">
                <Time value={e.at} seconds className="text-[var(--color-muted)]" />
                <span>{e.token}</span>
                <span className="break-all">{e.method} {e.route}</span>
                <span className={e.reason ? "text-[var(--color-danger)]" : "text-[var(--color-muted)]"}>{e.status}{e.reason && ` ${e.reason}`}</span>
                <span className="text-[var(--color-muted)]">{e.client_ip}</span>
              </div>
            ))}
          </div>
        </details>
      )}
    </div>
  );
}
