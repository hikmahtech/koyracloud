import { PublicNav, Footer } from "../components/Chrome.jsx";

function Code({ children, label }) {
  return (
    <div className="card overflow-hidden my-4">
      {label && (
        <div className="px-4 py-2 border-b border-[var(--color-line)] mono text-xs text-[var(--color-muted)]">
          {label}
        </div>
      )}
      <pre className="mono text-[12.5px] leading-relaxed p-4 overflow-auto codeblock m-0">{children}</pre>
    </div>
  );
}

const NAV = [
  ["quickstart", "Quickstart"],
  ["manifest", "The manifest"],
  ["fields", "Manifest fields"],
  ["runtime", "Runtimes & build"],
  ["dockerfile", "Bring your own Dockerfile"],
  ["deploy", "Push-to-deploy"],
  ["static", "Static sites"],
  ["domains", "Custom domains"],
  ["secrets", "Secrets & env"],
  ["analytics", "Analytics & uptime"],
  ["persistence", "Persistence"],
  ["pinning", "Pinning stateful apps"],
  ["background", "Workers, cron & Redis"],
  ["architecture", "How it works"],
];

function Field({ name, req, children }) {
  return (
    <tr className="border-t border-[var(--color-line)] align-top">
      <td className="py-2.5 pr-4 mono text-acid whitespace-nowrap">{name}</td>
      <td className="py-2.5 pr-4 mono text-xs text-[var(--color-muted)]">{req ? "required" : "optional"}</td>
      <td className="py-2.5 text-sm text-[var(--color-fg)]">{children}</td>
    </tr>
  );
}

export default function Docs() {
  return (
    <div className="grid-bg min-h-screen">
      <PublicNav />
      <div className="max-w-6xl mx-auto px-6 py-12 grid lg:grid-cols-[200px_1fr] gap-12">
        {/* sidebar */}
        <aside className="hidden lg:block">
          <div className="sticky top-24">
            <div className="eyebrow mb-4">Documentation</div>
            <nav className="flex flex-col gap-1.5 text-sm">
              {NAV.map(([id, label]) => (
                <a key={id} href={`#${id}`}
                   className="text-[var(--color-muted)] hover:text-[var(--color-fg)] no-underline py-1">
                  {label}
                </a>
              ))}
            </nav>
          </div>
        </aside>

        <article className="max-w-3xl min-w-0 prose-koyra">
          <div className="eyebrow">Get started</div>
          <h1 className="font-display text-4xl mt-3 mb-2">Deploy a repo</h1>
          <p className="text-[var(--color-muted)]">
            koyracloud builds your app into a container image, pushes it to a built-in
            registry, and runs it on the swarm. You describe how to build and start it in a
            <span className="mono text-acid"> .paas/app.yaml</span> manifest — or bring your own
            <span className="mono"> Dockerfile</span>.
          </p>

          <div className="card p-4 mt-5 text-sm text-[var(--color-muted)]">
            Want to run your <i>own</i> koyracloud? It's open source — the full
            self-host walkthrough (Docker Swarm, Traefik, NFS, DNS) is in the{" "}
            <a href="https://github.com/hikmahtech/koyracloud/blob/main/docs/SELF-HOST-TUTORIAL.md"
               target="_blank" rel="noreferrer" className="text-acid no-underline hover:underline">
              self-host tutorial</a> on GitHub.
          </div>

          <Section id="quickstart" title="Quickstart">
            <ol className="list-decimal ml-5 space-y-2 text-[var(--color-fg)]">
              <li>Add <span className="mono text-acid">.paas/app.yaml</span> to your repo (see below) and push.</li>
              <li>Sign in, click <b>New App</b>, paste the repo URL and branch.</li>
              <li>Open <b>Secrets</b> and set anything your app needs (e.g. <span className="mono">SECRET_KEY</span>).</li>
              <li>Hit <b>Deploy</b> and watch the live log. Your app comes up at
                <span className="mono text-acid"> &lt;name&gt;-&lt;token&gt;.apps.example.com</span>.</li>
            </ol>
            <p className="text-[var(--color-muted)] mt-3">
              Prefer to start from something runnable? The{" "}
              <a href="https://github.com/hikmahtech/koyracloud/tree/main/examples"
                 target="_blank" rel="noreferrer" className="text-acid no-underline hover:underline">
                examples</a> on GitHub have complete manifests for a FastAPI+React app and a static site.
            </p>
          </Section>

          <Section id="manifest" title="The manifest">
            <p className="text-[var(--color-muted)]">A complete example for a FastAPI + Vite app:</p>
            <Code label=".paas/app.yaml">{`name: lens-inventory
runtime: python+node
subdomain: lens.apps.example.com   # default host (optional)
port: 8000
build:
  - pip install -r requirements.txt
  - bash -c "cd web && npm ci && npm run build"
predeploy:
  - alembic upgrade head
start: uvicorn app.main:app --host 0.0.0.0 --port 8000
persist:
  - data
healthcheck: /health
env:
  CORS_ORIGINS: https://lens.apps.example.com
secrets:
  - SECRET_KEY`}</Code>
          </Section>

          <Section id="fields" title="Manifest fields">
            <div className="card overflow-x-auto">
              <table className="w-full text-left border-collapse">
                <tbody>
                  <Field name="name" req>Stack + service identity. Alphanumeric, <span className="mono">-</span>, <span className="mono">_</span>.</Field>
                  <Field name="runtime" req><span className="mono">python</span>, <span className="mono">node</span>, <span className="mono">python+node</span>, <span className="mono">static</span>, <span className="mono">dockerfile</span>, or <span className="mono">go</span> (two-stage <span className="mono">golang:1.23</span> → distroless build; no shell or python3 in the runner, so <span className="mono">healthcheck</span>/<span className="mono">predeploy</span> aren't supported — koyracloud rejects the combination).</Field>
                  <Field name="dockerfile">Path to your repo's own Dockerfile (or set <span className="mono">runtime: dockerfile</span> for <span className="mono">./Dockerfile</span>). koyracloud builds it as-is; <span className="mono">build</span>/<span className="mono">start</span> are ignored.</Field>
                  <Field name="root">Build-context subdirectory for a monorepo app — e.g. <span className="mono">marketing/site</span>. The Docker context (and <span className="mono">dockerfile</span> path) are scoped to it; the rest of the repo can build separately. Blank = repo root.</Field>
                  <Field name="start">The command that starts your server (becomes the container command). Must bind <span className="mono">0.0.0.0</span> on <span className="mono">port</span>. Not needed for <span className="mono">static</span> / <span className="mono">dockerfile</span>.</Field>
                  <Field name="static_dir">For <span className="mono">runtime: static</span>: directory to serve. Auto-detected (<span className="mono">dist/build/public/out/_site</span> or repo root) if omitted.</Field>
                  <Field name="spa">For <span className="mono">runtime: static</span>: <span className="mono">true</span> always falls back to <span className="mono">index.html</span> (SPA); <span className="mono">false</span> serves real 404s. Omit to auto-detect — a <span className="mono">404.html</span> in the build (Next.js exports ship one) → real 404s, else SPA fallback.</Field>
                  <Field name="headers">For <span className="mono">runtime: static</span>: extra response headers (string map) sent on every response. <span className="mono">X-Content-Type-Options: nosniff</span> and <span className="mono">X-Frame-Options: SAMEORIGIN</span> are sent by default unless overridden here.</Field>
                  <Field name="port" req>Container port Traefik routes to.</Field>
                  <Field name="build">Image build steps (become <span className="mono">RUN</span> layers). Cached by Docker's layer cache; unchanged deps aren't reinstalled.</Field>
                  <Field name="predeploy">Commands run on every start before the app — e.g. migrations. Must be idempotent.</Field>
                  <Field name="subdomain">Default host. Falls back to <span className="mono">&lt;name&gt;-&lt;token&gt;.apps.example.com</span> (a random token keeps names from colliding). Manage more in the Domains tab.</Field>
                  <Field name="persist">Directories that survive redeploys (NFS-backed volumes, mounted into the container).</Field>
                  <Field name="persist_local">Like <span className="mono">persist</span>, but on the disk of the node the app is pinned to. Use it for SQLite (see Persistence below).</Field>
                  <Field name="cpu">CPU limit for the web service, e.g. <span className="mono">"0.5"</span>. Falls back to the instance default (capped so one app can't starve a node).</Field>
                  <Field name="memory">Memory limit for the web service, e.g. <span className="mono">256M</span>. Falls back to the instance default.</Field>
                  <Field name="cpu_reserve / memory_reserve">What swarm sets aside for the web service on its node, e.g. <span className="mono">"0.25"</span> / <span className="mono">384M</span>, so the scheduler counts it when placing apps. None when blank.</Field>
                  <Field name="healthcheck">HTTP path probed for liveness, e.g. <span className="mono">/health</span>. The probe execs <span className="mono">python3</span> <i>inside your container</i> — with your own Dockerfile, an image without <span className="mono">python3</span> builds and starts fine, then swarm kills it when the probe fails (Alpine: <span className="mono">RUN apk add --no-cache python3</span>, or omit the field).</Field>
                  <Field name="replicas">Copies of the web process, default <span className="mono">1</span>. Set it here, not with <span className="mono">docker service scale</span>: every deploy resets the count to this value. Swarm spreads the copies over nodes when it can; if the instance places every app on one node, they all run there and survive a crashed copy but not a lost node. Requests go to any copy, with no sticky sessions, so keep sessions and other shared state in Redis or the database, not in process memory. With the built-in runtimes each copy runs <span className="mono">predeploy</span> when it starts, so those commands must be safe to run twice at once. With an NFS server the copies share their <span className="mono">persist</span> directories (keep a SQLite file there to one copy); without one, each node keeps its own. A pinned app refuses more than one copy.</Field>
                  <Field name="env">Non-secret environment defaults baked into the deploy.</Field>
                  <Field name="secrets">Names of secrets to inject at deploy. Set their values in the UI — never commit them.</Field>
                  <Field name="redis"><span className="mono">true</span> provisions a scoped Redis and injects <span className="mono">REDIS_URL</span>. Namespace keys + channels as <span className="mono">&lt;name&gt;:</span> (see below).</Field>
                  <Field name="workers">Always-on background processes off the same image — <span className="mono">[{`{name, start, replicas?, cpu?, memory?, cpu_reserve?, memory_reserve?}`}]</span>. No HTTP port.</Field>
                  <Field name="cron">Scheduled jobs — <span className="mono">[{`{name, schedule, command}`}]</span>. 5-field cron, UTC, run to completion.</Field>
                  <Field name="notify">Deploy-failure webhook — <span className="mono">{`{on_failure: <https url>}`}</span>. On a failed deploy koyracloud POSTs JSON <span className="mono">{`{app, deploy_id, status, error, log_tail}`}</span> to it (best-effort). The old service keeps running.</Field>
                </tbody>
              </table>
            </div>
          </Section>

          <Section id="runtime" title="Runtimes & build">
            <p className="text-[var(--color-muted)]">
              Each deploy builds a per-app image — from a <span className="mono">Dockerfile</span> koyracloud
              generates (base <span className="mono">python:3.12</span> + <span className="mono">node:22</span>, your
              <span className="mono"> build</span> steps as layers) or your repo's own. It's built on local
              disk (off NFS, layer-cached), pushed to the internal registry, and the container runs from
              the image — so the app reads no code over NFS and can run on any node.
            </p>
            <p className="text-[var(--color-muted)] mt-3">
              Build-time env (<span className="mono">NEXT_PUBLIC_*</span>, <span className="mono">VITE_*</span>) is
              passed as build args, so client bundles bake the right values. Secrets are injected at run time
              only. Single-container model: serve your built frontend from your backend (e.g. FastAPI
              <span className="mono"> StaticFiles</span>) so API and SPA share one origin and port.
            </p>
          </Section>

          <Section id="dockerfile" title="Bring your own Dockerfile">
            <p className="text-[var(--color-muted)]">
              Already containerized? Set <span className="mono">runtime: dockerfile</span> and koyracloud builds
              your image as-is and runs it as a managed service — you still get domains, env/secrets, logs and rollback.
            </p>
            <Code label=".paas/app.yaml">{`name: my-app
runtime: dockerfile        # or: dockerfile: docker/Dockerfile
port: 8000
healthcheck: /health
secrets:
  - DATABASE_URL`}</Code>
            <p className="text-[var(--color-muted)]">
              One gotcha: <span className="mono">healthcheck:</span> execs
              <span className="mono"> python3</span> inside <i>your</i> container. A slim/alpine
              image without it builds and starts fine — then swarm kills it when the probe fails.
              Install it (<span className="mono">RUN apk add --no-cache python3</span>) or drop the
              <span className="mono"> healthcheck</span> field.
            </p>
          </Section>

          <Section id="deploy" title="Push-to-deploy">
            <p className="text-[var(--color-muted)]">
              Turn on <b>Auto-deploy</b> in the app's Settings and add a GitHub webhook to your repo
              (the Settings tab shows the URL + secret). Choose the event it sends:
              <span className="mono"> push</span> deploys on every push; <span className="mono">workflow_run</span>
              deploys only after a GitHub Actions run finishes successfully — so repos with CI deploy after it passes.
            </p>
            <p className="text-[var(--color-muted)]">
              <b className="text-[var(--color-fg)]">Renaming the repo on GitHub?</b> Deliveries
              are matched by repository name, so do it in this order: rename on GitHub, edit
              <b> Repository</b> in Settings, push once and check it deploys — and only then let
              anything else take the old name. GitHub allows the old name to be reused, and a repo
              sitting there while your app still points at it would deploy over your app.
              Only the app's owner (or an admin) can change the URL.
            </p>
          </Section>

          <Section id="static" title="Static sites (Netlify-style)">
            <p className="text-[var(--color-muted)]">
              For frontend-only / static sites, koyracloud serves the files itself —
              no server command needed. Use <span className="mono">runtime: static</span>:
            </p>
            <Code label=".paas/app.yaml">{`name: my-site
runtime: static
# optional: build a frontend first, then serve the output
build:
  - bash -c "npm ci && npm run build"
static_dir: dist        # auto-detected if omitted`}</Code>
            <p className="text-[var(--color-muted)]">
              <b className="text-[var(--color-fg)]">Zero-config:</b> if a repo has
              <span className="mono"> index.html</span> (at the root or in
              <span className="mono"> dist/build/public/out/_site</span>) and <i>no</i>
              manifest at all, koyracloud auto-detects it as a static site and serves
              it — just connect the repo and deploy. SPA client-side routes fall back to
              <span className="mono"> index.html</span>, and the analytics beacon is
              injected automatically.
            </p>
          </Section>

          <Section id="domains" title="Custom domains">
            <p className="text-[var(--color-muted)]">
              Every app gets <span className="mono text-acid">&lt;name&gt;-&lt;token&gt;.apps.example.com</span> automatically.
              To attach your own domain, open the app's <b>Domains</b> tab and add it. If Cloudflare for SaaS
              is configured, koyracloud registers it as a custom hostname and shows the two CNAME records to
              add at <i>your</i> registrar — the Cloudflare edge then mints and auto-renews TLS (Vercel-style,
              no nameserver move):
            </p>
            <Code label="DNS (your registrar)">{`Type   Host                    Value
CNAME  yourdomain              origin.<your-saas-zone>
CNAME  _acme-challenge.yourdomain   <shown in the Domains tab>`}</Code>
            <p className="text-[var(--color-muted)]">
              The Domains tab shows each domain's cert status (Pending → Active). Set any domain as
              <b> primary</b>; all attached domains route to the same app. (Without Cloudflare for SaaS,
              point an A record at the host and Traefik mints a Let's Encrypt cert instead.)
            </p>
          </Section>

          <Section id="secrets" title="Secrets & env">
            <p className="text-[var(--color-muted)]">
              List secret <i>names</i> in the manifest; set their <i>values</i> in the app's
              <b> Secrets</b> tab. They're encrypted at rest (Fernet) and injected as environment
              variables at deploy time. Non-sensitive config goes in <span className="mono">env:</span>.
            </p>
            <p className="text-[var(--color-muted)] mt-3">
              <b>Private repo the platform can't see?</b> Add a secret named
              <span className="mono"> KOYRA_GIT_TOKEN</span> holding a GitHub token with read access
              to the repo (fine-grained, Contents: read-only). It is used only to clone and is never
              injected into your app.
            </p>
            <p className="text-[var(--color-muted)] mt-3">
              <b>Several apps from one repo?</b> Set an env var
              <span className="mono"> KOYRA_MANIFEST</span> to another manifest in the repo, such as
              <span className="mono"> .paas/tenant.yaml</span>, and that app deploys from it instead of
              <span className="mono"> .paas/app.yaml</span>. The file must exist at the deployed ref. The
              variable is read by the deployer only and is not passed to your app.
            </p>
          </Section>

          <Section id="analytics" title="Analytics & uptime">
            <p className="text-[var(--color-muted)]">
              Every app gets built-in, cookieless <b className="text-[var(--color-fg)]">analytics</b>
              (pageviews, unique visitors, top pages/referrers) and an
              <b className="text-[var(--color-fg)]"> uptime monitor</b> (koyracloud probes your
              app and tracks up/down + 24h %). Both are on the app's tabs and header.
            </p>
            <p className="text-[var(--color-muted)] mt-3">
              Static sites get the analytics beacon injected automatically. For dynamic
              apps, paste the one-line snippet from the <b>Analytics</b> tab. Analytics is
              opt-out per app. Set an email in <b>Settings → Email alerts</b> to be notified
              on deploy success/failure and down/recovered (when the instance has email configured).
            </p>
          </Section>

          <Section id="persistence" title="Persistence">
            <p className="text-[var(--color-muted)]">
              Directories under <span className="mono">persist:</span> live on the NFS-backed volume and
              survive redeploys and reschedules. Uploads and other plain files are a good fit.
            </p>
            <p className="text-[var(--color-muted)] mt-3">
              <b className="text-[var(--color-fg)]">Do not keep a SQLite database on NFS.</b> SQLite needs file
              locks that NFS does not reliably give. After a short network fault an open database can fail with
              {" "}<span className="mono">disk I/O error</span> until the app restarts. List its directory under
              {" "}<span className="mono">persist_local:</span> instead, and turn on <b>Pin to node</b> in Settings:
            </p>
            <Code label=".paas/app.yaml">{`persist: [uploads]
persist_local: [data]            # on the pinned node's own disk`}</Code>
            <p className="text-[var(--color-muted)] mt-3">
              That data lives on one disk. koyracloud does not back it up, and the app is down while its node is
              down, so copy it somewhere else on a schedule, from a
              worker or on the node: a cron job does not see these files. The app needs a recorded node, so deploy
              a new app once with <b>Pin to node</b> on before you add the key. A deploy that would start without
              existing data is refused, and its log prints the command that copies the files.
            </p>
          </Section>

          <Section id="pinning" title="Pinning stateful apps">
            <p className="text-[var(--color-muted)]">
              By default an app isn't pinned to any node — Swarm can run or reschedule it
              anywhere. That's fine as long as its state lives under <span className="mono">persist:</span>,
              but an app that keeps state on the <b className="text-[var(--color-fg)]">node's local disk</b> instead
              would have that data orphaned by a reschedule.
            </p>
            <p className="text-[var(--color-muted)] mt-3">
              Turn on <b className="text-[var(--color-fg)]">Pin to node</b> in the app's <b>Settings</b> tab to keep
              it on the one node it's already running on. It takes effect on the app's <b>next deploy</b> — it
              won't move or restart a container that's already running, so redeploy the app to enforce it
              immediately.
            </p>
            <p className="text-[var(--color-muted)] mt-3">
              A pinned app runs one copy. A deploy with <span className="mono">replicas</span> above 1 fails
              before it builds, because the data on its node can't be shared with copies on other nodes.
            </p>
          </Section>

          <Section id="background" title="Workers, cron & Redis">
            <p className="text-[var(--color-muted)]">
              An app can run background work from the <b>same repo and image</b> as its web
              process — declared in the manifest, no extra service to wire up:
            </p>
            <Code label=".paas/app.yaml">{`redis: true                      # scoped Redis + injected REDIS_URL

workers:                         # always-on, no HTTP port
  - name: events
    start: python -m app.worker
    replicas: 1                  # optional (default 1); cpu/memory optional

cron:                            # 5-field schedules, UTC
  - name: nightly
    schedule: "0 2 * * *"
    command: python -m app.jobs.nightly`}</Code>
            <ul className="list-disc ml-5 space-y-2 text-[var(--color-fg)]">
              <li><b>Workers</b> are extra services off the one image — same env, secrets and
                <span className="mono"> REDIS_URL</span>, no router, no healthcheck. They don't run the
                web's <span className="mono">predeploy</span>. Status + logs live on the app's
                <b> Background</b> tab.</li>
              <li><b>Cron</b> jobs run to completion on schedule (UTC) from the app's live image, with
                per-run status, logs and a <b>Run now</b> button. No catch-up: a job overdue after
                downtime fires once, not per missed slot.</li>
              <li><b>Redis</b> is one shared instance, <b>isolated per app by an ACL user</b>: you may
                only touch keys and pub/sub channels prefixed <span className="mono text-acid">&lt;name&gt;:</span>
                (e.g. <span className="mono">my-app:jobs</span>) — other names are rejected. It runs
                <span className="mono"> noeviction</span>, so it back-pressures instead of silently
                dropping a queue. A typical pattern: the web app
                <span className="mono"> RPUSH</span>es to <span className="mono">my-app:jobs</span> and a
                worker <span className="mono">BLPOP</span>s it.</li>
            </ul>
          </Section>

          <Section id="architecture" title="How it works">
            <Code>{`repo (.paas/app.yaml — or your own Dockerfile)
   │  control plane clones @ commit → LOCAL build dir (off NFS)
   ▼
docker build   →  per-app image  (layer-cached)
   ▼
docker push    →  internal registry koyracloud runs
   ▼
docker stack deploy  →  Swarm service (Traefik labels, secrets, persist)
   ▼
Swarm pulls + runs on ANY node  ·  predeploy (migrate) · start
   ▼
https://<host>  ·  TLS at the edge, or minted by Traefik`}</Code>
            <p className="text-[var(--color-muted)]">
              The control plane is a single service on the swarm manager that renders a Docker
              stack from your manifest and drives the cluster. Each deploy builds your app into an
              image on local disk and runs the container from it — the app never reads code over
              NFS, so any node can pull, run and reschedule it. NFS is used only for persisted data.
              A deploy is marked <b>live</b> only after the service actually converges — every
              replica running (and healthy) on the new image; otherwise it fails with the real
              task error instead of pretending.
            </p>
          </Section>

          <div className="mt-12 card p-6 flex items-center justify-between flex-wrap gap-4">
            <span className="text-[var(--color-muted)]">Ready?</span>
            <a href="https://github.com/hikmahtech/koyracloud" target="_blank" rel="noreferrer"
               className="btn btn-primary">Self-host it ↗</a>
          </div>
        </article>
      </div>
      <Footer />
    </div>
  );
}

function Section({ id, title, children }) {
  return (
    <section id={id} className="mt-12 scroll-mt-24">
      <h2 className="font-display text-2xl mb-3">{title}</h2>
      {children}
    </section>
  );
}
