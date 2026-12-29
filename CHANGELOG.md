# Changelog

Notable changes to koyracloud. The project is in **alpha** (`0.1.0`); these notes
track functional changes by theme rather than tagged semver releases. Newest first.

## 2026-12

### Added

- **Keep an app's data on its node** — `persist_local:` in the manifest stores a directory on the
  disk of the node the app is pinned to, for SQLite and other files that NFS cannot hold safely. A
  deploy that would start without its existing data is refused, until someone presses Forget in
  Settings (#109).
- **Hand an app to another user** — an admin can change the owner on the Settings tab, or with
  `PUT /api/apps/{id}/owner` (#80).
- **Read-only MCP server** — `mcp/server.py` lets Claude Code or another AI client see apps, deploys,
  cron runs and logs with a `read` token. It cannot change anything and refuses admin tokens. Log
  text is cleaned, masked, cut to 12,000 characters and marked as untrusted, and the three log tools
  ask you each time. One file, no dependencies, Python 3.11 or newer. Setup and limits are in
  `mcp/README.md` (#173).
- **Alerts for cron jobs** — an email when a job starts to fail and when it works again, and
  `koyracloud_cron_last_run_failed` for as long as it fails.
- **Read-only API tokens** — a token now has a scope, chosen when it is made. `read` can see apps,
  deploys and logs, cannot change anything or read env values, and can be
  limited to some apps. New API routes are closed to it by default. Existing tokens stay `admin` and
  work as before. `POST /api/tokens` now requires `scope` (#135).
- **Token expiry is a choice** — any token, `read` ones too, can have an expiry or none, and an admin
  can change it later on the Team page. Before, a `read` token had to expire within 90 days.
- **API token limits and audit** — `read` tokens get 120 calls a minute, 20 log reads a minute and
  200 a day; `admin` tokens get 600 calls a minute. Each token call is logged by token name, and the
  Team page shows refused calls and writes (#135).
- **Web replicas in the manifest** — a top-level `replicas:` (default 1) sets how many copies of
  the web process run. Before, the web service was always rendered with 1, so a count set with
  `docker service scale` lasted only until the next deploy (#112). Each copy runs `predeploy` at
  start, and the deploy waits longer for more copies, as they are replaced one at a time. A pinned
  app refuses more than one copy: it keeps its data on one node.

### Changed

- **Dashboard** — removing a domain, deleting a secret, revoking a token, removing a member and
  redeploying an old commit now ask first. Each deploy in the history has a "log" link to its stored
  log. The open tab is in the URL (`?tab=env`) (#171).
- **Site and blog are easier to find and read** — titles match what people search for, the home page
  shows its FAQ, and every post links to related ones. Wrong examples and claims in the older posts
  are fixed: all manifests in them now parse (#172).
- **Shorter search titles** — the docs page and five blog posts have titles under 60 characters and
  descriptions under 160, so search results can show them whole. Headlines on the pages are the
  same (#208).
- **Smaller, safer control-plane image** — Python packages come from `uv.lock`, the versions CI
  tests. Base images are pinned by digest and the docker CLI is 29.10.2 (was 27.5.1). `curl` and
  `pip` are no longer in the image. A scan on 2026-12-23 found no known vulnerability with a fix
  (was 1 critical, 29 high).
- **CI tests the image before it ships** — each pull request builds, starts and scans it, builds the
  runtime image, and runs the web tests and the 8 UI-serving tests that were always skipped. Actions
  are pinned by commit, and Dependabot proposes updates each week.
- **`.dockerignore` lists what goes in** — `deploy/koyracloud.env` and local `.env` files stay out of
  the build context.

### Fixed

- **A fresh install works with the example settings** — `install.sh` creates the Redis directory and
  refuses the example apps domain. Your Traefik network, cert resolver and entrypoint now also reach
  the apps, not only the dashboard (#102).
- **`deploy.sh` no longer replaces a released image without asking** — use
  `--settings-only` to keep it and apply your settings, or `--build` for your checkout. It also stops when its docker context is not the control node (#102).
- **The apex redirector deploys an edited Caddyfile** — set `KOYRA_APEX_HASH` as its stack file shows (#102).
- **Misspelled manifest keys are reported** — `worker:` for `workers:` removed the workers of an app
  without a word. The deploy log and `koyra validate` now warn about each unknown key, also inside
  workers, cron jobs and `notify`. **The next release refuses them**; `koyra validate --strict` does it
  now (#93).
- **A new runtime image reaches the apps** — a deploy now builds again when the base image changed.
  Before, it reused the old image and said it was live. `deploy.sh` builds and pushes the runtime
  image too. The first deploy of each app after this update builds once more (#94).
- **"Rebuild" button** — builds an app again without the cache, on the newest base image. "Redeploy" of
  an older deploy brings back exactly the image that ran then, and cron jobs use the live image (#94).
- **Deploys warn about a public build value stored as a secret**, such as `VITE_API_KEY` (#94).
- **Static sites** — `/docs` redirects to `/docs/`, a missing script or image is a 404 instead of the
  home page, and pages in other encodings keep their characters. Needs the new runtime image (#101).
- **A locked database no longer ends a deploy** — log lines and status changes that cannot be written
  are kept and written again, for up to a minute (#123).
- **Deploys warn about a missing health check** — without one, a redeploy can cause a short outage.
  The deploy log says how to add it, also for apps with their own Dockerfile (#144).
- **"Unknown" instead of "offline"** — when docker does not answer, the API says 503 and the dashboard
  shows "unknown". Before, every app looked offline and its workers seemed gone. A deploy keeps
  waiting instead of failing (#91).
- **The health check covers what a rollout needs** — `/api/health` answers 503 until the database and
  docker have worked once, so swarm can roll back a version that cannot use them. Later trouble does
  not restart the control plane (#100).
- **An app whose service is gone counts as down.** Traefik's 404 used to count as up (#100).
- **Cron jobs** — a job that times out keeps its error output (#86). A job that waits for a first live
  deploy says so (#100).
- **Cloudflare errors are logged and shown** — a domain that Cloudflare refused says so, instead of
  showing the wrong DNS advice, and "verify" reports a failed check (#100).
- **Deleting an app stops it first** — if docker cannot remove its services, the app stays in the
  dashboard and the API answers 503, so you can try again. Before, the app could vanish and keep
  running. A delete during a deploy is refused with 409 (#98).
- **The API no longer reports success for work not done** — removing a member or secret that does not
  exist answers 404. "Run now" answers 409 when there is no live deploy, and otherwise returns the
  `run_id`. Turning analytics on or off requires `enabled`. An unknown `/api/` path answers 404, not
  the dashboard page (#99).
- **Deploys warn about missing secrets and bad names** — the log names secrets that the manifest
  lists but that have no value, and variables whose name cannot be passed to the build. Names are
  trimmed when saved (#99).
- **A cron job or deploy whose secrets cannot be decrypted shows as failed** instead of as nothing (#99).
- **Cut cron logs say so** — a run's log that is too long now starts with a notice, and no longer
  starts in the middle of a line, which could be half of a secret (#173).
- **Blog corrections reach the site** — when Payload also has a post, the copy that changed last is
  used. Before, Payload always won, so changes to a post's file were built but never shown (#172).
- **A lost alert is no longer silent** — a failed email is retried, logged and shown on the app's
  Settings tab, and the deploy log says whether the `notify.on_failure` webhook was delivered. Both
  count in `koyracloud_alerts_failed_total`. `PUT /api/apps/{id}/notify` without `notify_email` is now
  refused; it used to clear the address (#97).
- **Refused sign-ins are logged** — with the GitHub login, so an admin can invite the person (#114).
- **Known values are hidden in logs** — deploy, runtime, worker and cron logs and task errors show
  `[redacted:NAME]` in place of the app's secrets and the platform's own credentials. Failure emails
  and webhooks hide plain env values too. Values under 8 characters are not covered (#135).
- **Repo logins stay out of the server log** — a login that is part of an app's repo URL no longer
  shows there after a failed clone or a change of URL.
- **Times are in your local time** — the API now sends every time as UTC with a zone
  (`2026-12-24T10:15:00Z`). It used to send no zone, so the dashboard was off by the viewer's UTC
  offset. Hover shows the zone and UTC. Cron schedules stay in UTC and show the next run in local
  time (`next_run_at` in `GET /api/apps/{id}/background`) (#170).
- **Dashboard on a phone** — pages no longer overflow sideways, and the landing page hero is no
  longer cut off. A rejected form field, such as an app name with capitals, shows the error; it used
  to blank the page (#171).
- **The dashboard no longer hides failed requests** — every save, delete and list on the app page
  shows the API's error. The env editor opens only after its variables have loaded: a failed read
  used to show an empty editor, and Save then deleted every variable (#92). A failed refresh keeps
  what is on screen, unsaved edits included.
- **Log panes tell the truth** — an empty log shows "(no output)", not "loading…". The live deploy
  log reconnects after a dropped connection and says so, and the stream sends a keepalive during
  quiet build steps (#103).
- **Restarts no longer push out older backups** — koyracloud made a backup at every start and kept
  only the newest 14, so a day of deploys could erase a week of history. It now waits until the next
  one is due.
- **Backups are checked and visible** — each snapshot is verified before it counts, a failure is
  logged and tried again after 10 minutes, and `koyracloud_backup_age_seconds` and
  `koyracloud_backup_snapshots` let you alert on it. `restore` refuses a damaged snapshot and leaves
  the live database alone (#89).
- **A failed build no longer copies env values into the deploy log** — the error quoted the whole
  `docker build` command, `--build-arg` values included, and also went out in the failure email and
  webhook.
- **Apps recover by themselves when Redis restarts** — a restart wipes the per-app Redis users,
  which were only re-created by a deploy, so every app with `redis: true` lost its login until then.
  The control plane now restores missing users within a minute, and exports
  `koyracloud_redis_acl_users_missing` (#88, #90).
- **A restart during a cron run no longer stops that job for good** — the interrupted run is marked
  failed once it is past the job timeout, and the schedule continues (#90).
- **Deploys of services with more than 6 copies converge** — the status call kept only the first
  6 tasks, so the deploy wait could never count 7 or more new tasks and timed out (#104).

## 2026-10

### Added

- **Choose an app's manifest** — an app env var `KOYRA_MANIFEST` (for example
  `.paas/tenant.yaml`) makes the deployer read that file instead of `.paas/app.yaml`. Several
  apps can then deploy one repo with different manifests: a public demo with a persisted
  volume and a nightly reset, and customer copies without either. The file must exist in the
  repo at the deployed ref; there is no fallback to `.paas/app.yaml`, which would deploy the
  settings the app opted out of. A blank value, or `KOYRA_MANIFEST` set as a secret, fails the
  deploy for the same reason. The variable is not passed to the build, the container or cron jobs.

### Fixed

- **Cron jobs no longer get `KOYRA_GIT_TOKEN`** — a cron job's environment took every app secret,
  so the clone-only token reached the job's container. It is now left out, as it always was for
  the web and worker services.

## 2026-09

### Added

- **An app's repository URL is editable** — Settings now has a Repository field, not a
  read-only line. Until now a repo rename broke an app permanently: the webhook matches by
  URL slug, so the app quietly stopped auto-deploying, and because GitHub lets the old name
  be reused, a *new, unrelated* repo taking that name would have deployed over the running
  app on its first push. Changing the URL is owner/admin only (the same bar as deleting the
  app — members keep branch and the toggles) and clears `webhook_seen_at` /
  `webhook_rejected_at`, so the UI stops vouching for the old repo's hook. Built images are
  kept: a commit sha pins its tree, and cron runs resolve their image from those rows. The
  old URL, the new one and who changed it are logged. Safe order for a rename: rename on
  GitHub → edit the URL here → confirm one push deploys → only then reuse the old name.
- **Deploy your private repos with your own GitHub access, Vercel-style** — sign-in can
  now go through a **GitHub App** (`GITHUB_APP_SLUG`, see the self-host tutorial §7).
  Users install the app on the repos they choose and pick them from a list on the New
  app page; koyracloud clones with their read-only token, kept encrypted per user and
  refreshed automatically. The platform PAT is still the fallback (and `KOYRA_GIT_TOKEN`
  still wins per app), so a repo the user's token cannot see is retried with the platform
  token instead of failing. Nothing changes for installs that keep a plain OAuth App.
- **App members** — an app's owner (or an admin) can add teammates by GitHub login on the
  Settings tab. Members see the app in their list and operate it (deploy, env, secrets,
  domains); deleting it or changing members stays with the owner. Members still have to be
  on the instance allow-list to sign in.
- **Build hint for `X: not found` after `npm ci`** — with `NODE_ENV: production` in the
  manifest `env:` block, npm skips devDependencies at build time (typescript, drizzle-kit,
  vite…). The deploy log now says so and points at `npm ci --include=dev`.

## 2026-08

### Fixed

- **The dashboard no longer loads the marketing GA tag** (#132). Our own use of `/apps/*`
  was most of koyracloud.com's GA sessions. The tag now goes only into the prerendered
  marketing pages; dashboard routes get a bare `app.html`, and a signed-in browser sends no
  hits from `/` either.
- **`www.<host>` 301s to `<host>`** (#131). It used to reach Traefik with no router and 404.
  A Traefik label change: it takes effect on the next `./deploy/deploy.sh`, not on a CI
  image roll.
- **A webhook we reject no longer looks like a webhook that was never set up** (#82) — a
  repo hook configured with the wrong secret fails the HMAC check, and until now that left
  no trace anywhere: `webhook_seen_at` is only stamped *after* verification, so a
  wrong-secret hook and a missing hook were indistinguishable. Auto-deploy silently never
  fired while the UI insisted GitHub had never called, sending operators off to re-add a
  hook that already existed. Rejected deliveries now record `webhook_rejected_at` (repo
  read from the unverified body — a timestamp is all that's taken from it) and log a
  warning naming the repo; the next delivery that verifies clears it, so fixing the secret
  turns the UI green on GitHub's next call. Found in prod after a repo went two months
  without a single auto-deploy.
- **Build-args now reach buildpack builds** (#83) — generated Dockerfiles declared no
  `ARG`, and `docker build --build-arg` on an undeclared name is a *warning, not an error*,
  so every arg the deployer passed was silently discarded. Because the image tag is
  `<commit>-<sha256(build-args)>`, setting a `VITE_*`/`NEXT_PUBLIC_*` did force a full
  rebuild while the value still never reached the build — a rebuild that changed nothing,
  with no error. Each arg is now declared after `WORKDIR` and before `COPY` (in the
  `golang` stage for `runtime: go`, since `ARG` is per-stage). Env keys are unvalidated
  user input, so only `[A-Za-z_][A-Za-z0-9_]*` is emitted — a newline in a key would
  otherwise inject instructions into the generated Dockerfile. Apps with no env render
  byte-for-byte as before and their image tag is unchanged, so nothing rebuilds from this.
- **Cron jobs ran zero times** (#78, #79) — `scheduler.launch` built the job image as
  `koyra-app-<name>:<commit12>`, but since build-args-hash tagging the deployer only
  pushes `<commit12>-<argsHash>` (and `latest`). Every job was Rejected in ~2s with an
  empty log. The live tag is now resolved from `BuiltImage`, and jobs run synchronously
  via `docker run --rm` instead of a Swarm replicated job that multi-manager reconciliation
  re-executed across nodes and whose logs were lost.

## 2026-07

### Added

- **`runtime: go` buildpack** (#77) — go renders a two-stage Dockerfile of its own rather
  than layering on the shared python+node runtime image: `golang:1.23` runs the manifest's
  `build:` steps (defaulting to `CGO_ENABLED=0 go build -o /app/server .`), and a
  `gcr.io/distroless/static-debian12` runner copies in just the binary. `CMD` is exec-form
  because distroless has no shell, so a custom `start:` can be quoted but can't use `&&`,
  pipes or redirects, and a custom `build:` must still land the binary at `/app/server`.
  `healthcheck:` and `predeploy:` are rejected at manifest-parse time for this runtime —
  both need the `python3`/shell that distroless doesn't have, and without the guard the
  container would build and start cleanly and then be killed by swarm ~30-60s later.
- **Real 404s and response headers for static sites** (#76) — `koyra_static.py` used to
  SPA-fallback every unmatched path to `index.html` with HTTP 200, so crawlers probing
  invented URLs got soft-404s that cost crawl budget and read as duplicate content. An
  unmatched path now serves `404.html` with status 404 when the site ships one, and a new
  static-only `spa:` flag forces the choice (`true` = always SPA-fallback, `false` = always
  real 404s, unset = auto). `X-Content-Type-Options: nosniff` and `X-Frame-Options:
  SAMEORIGIN` are sent on every response including 404s, and an optional `headers:` map in
  the manifest is applied to every response and may override those defaults.
- **`notify.on_failure` webhook** (#61, #73) — a failed build correctly leaves the old
  service running, but nothing told anyone. A manifest `notify: { on_failure: <url> }`
  now gets a POST of `{app, deploy_id, status, error, log_tail}` (last ~50 log lines,
  read after the failure lines flush so the hints are included). Strictly best-effort with
  a 10s timeout and every exception swallowed, so a broken webhook can't delay or crash the
  failure path; a failure that happens before the manifest parses simply skips it. Only
  `http://`/`https://` URLs are accepted, rejected at parse time.
- **`koyra validate` — lint `.paas/app.yaml` before you push** (#74) — a CLI that reuses
  `manifest.parse_manifest` verbatim, so it enforces exactly what the control plane does
  with no second copy of the rules. Prints a one-screen summary and exits 0, or the parse
  error with its field path (`cron.0.schedule: invalid cron schedule: 'bad'`) and exits 1.
  `--strict` also warns on unknown top-level keys, which the parser otherwise ignores.
  Runs with no install:

  ```
  uvx --from "git+https://github.com/hikmahtech/koyracloud#subdirectory=control-plane" koyra validate
  ```
- **[`docs/PERMISSIONS.md`](docs/PERMISSIONS.md)** (#52, #59, #75) — first written by
  [@erikurt9](https://github.com/erikurt9) in #59, which reached the same conclusions
  against the same source files; #75 is the version that shipped. The minimum Docker socket,
  GitHub PAT/OAuth, webhook secret, Cloudflare token, Resend key, Redis password and
  filesystem access the control plane needs, each tied to the code path that uses it. Spells
  out that the Docker socket is root-equivalent on that node and that a socket proxy doesn't
  lower the ceiling, and that the Cloudflare token needs only `Zone → SSL and Certificates
  → Edit` — no DNS permission, since koyracloud never calls the DNS records API.
- **Single-node installs work out of the box** — the registry/redis NFS volumes and the
  homelab `monitoring` network are now opt-in overlays (`deploy/koyracloud-nfs.yml` when
  `KOYRA_NFS_SERVER` is set, `deploy/koyracloud-monitoring.yml` when `KOYRA_MONITORING=1`)
  instead of hard requirements baked into the stack; the base stack runs on one machine
  with local volumes and no NFS. `install.sh` now refuses placeholder config that used to
  fail silently (empty control node / allowlist / host / OAuth client id), verifies the
  context is a swarm manager and the secret generators exist, creates the host dirs on
  the control node, and stores skipped optional secrets as a single space (some Docker
  versions reject empty secrets). `KOYRA_TRAEFIK_NETWORK` now actually renames the edge
  network in the core stack. New [`docs/TROUBLESHOOTING.md`](docs/TROUBLESHOOTING.md)
  maps every known first-run error to its fix.
- **Webhook connectivity tracking** (#64) — the control plane records whether a repo's
  GitHub webhook has ever reached it and the Settings tab warns when auto-deploy is on
  with no webhook delivering.
- **Deploys wait for convergence before "live"** (#65) — a deploy is marked live only
  once every replica is Running (and healthy) on the new image; a task that can't start
  fails the deploy with the real task error instead of reporting success.
- **Static-site example manifests** (#56) — `examples/` ships runnable `.paas/app.yaml`
  starters (FastAPI+React, and a static Vite/Astro/Hugo-style site).
- **Opt-in per-app node pinning** (#62) — a **Pin to node** toggle in the app's Settings
  tab keeps a stateful app (one with data on the node's local disk rather than an NFS
  `persist:` volume) on the single Swarm node it's already running on, so a reschedule
  can't orphan that data. The default is unchanged — apps still run on any node and
  reschedule freely unless pinned. Enabling it records the node and enforces the
  constraint on the app's next deploy (it doesn't move a running container); web and
  workers co-locate, and a per-app pin takes precedence over the operator-wide
  `KOYRA_APP_NODE`. See [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md).

### Fixed

- **A `docker system prune` could break every buildpack build** (#66, #72) — the runtime
  image is a build-time-only `FROM`, so nothing running referenced it and a prune on the
  manager deleted it; every generated-Dockerfile build then failed with `pull access
  denied`. `install.sh` now pushes it to the instance registry and `KOYRA_RUNTIME_IMAGE`
  defaults to `127.0.0.1:5000/koyracloud-runtime:latest`, so `docker build` re-pulls the
  `FROM` on demand after any prune.
- **Intermittent `database is locked` deploy failures** (#67, #68) — the control-plane
  SQLite now lives on the control node's **local disk** (`KOYRA_DB_DIR`; WAL mode is
  unsupported on NFS) with periodic backups on the NFS (`KOYRA_BACKUP_DIR`), and deploy
  log writes are batched (~25 lines/1s per UPDATE, status changes immediate) instead of
  one write per docker output line. Migration runbook:
  [`docs/DISASTER-RECOVERY.md`](docs/DISASTER-RECOVERY.md) § "Moving the DB off NFS".
- **Friendlier build-failure messages** (#58, #60) — known failure signatures (pnpm/node
  version mismatch, missing `NEXT_PUBLIC_*`/`VITE_*` build args, python3-less alpine
  healthchecks) surface a one-line `Hint:` in the deploy log.

## 2026-06

### Added

- **Background workers, cron jobs & a shared Redis bus** (#12) — declare `workers:`,
  `cron:` and `redis: true` in `.paas/app.yaml`, all running from the same repo and
  built image as the web process:
  - `workers:` — always-on background processes (no HTTP port), one Swarm service each.
  - `cron:` — commands on a 5-field UTC schedule, launched to completion by a
    control-plane scheduler as Swarm run-to-completion jobs, with per-run status + logs
    and a **Run now** trigger.
  - `redis: true` — one koyracloud-owned Redis, **isolated per app** by an ACL user
    scoped to `<app>:*` keys/channels (stable injected `REDIS_URL`, `noeviction`).
  - A new **Background** tab surfaces worker status/logs, cron schedules + run history,
    and Redis status. Documented in the in-app Docs and the README.
- **Prometheus metrics + monitoring** (#17) — the control plane exposes `/metrics` and
  joins the `monitoring` overlay; adds per-app end-to-end reachability metrics, a
  `koyracloud-health` alert group, and a Grafana dashboard. Reuses the swarm's existing
  cadvisor / node-exporter / swarm-exporter / blackbox-exporter rather than reinventing
  them. See [`docs/MONITORING.md`](docs/MONITORING.md).
- **Self-host onboarding** (#15) — [`docs/SELF-HOST-TUTORIAL.md`](docs/SELF-HOST-TUTORIAL.md)
  (bare machines → swarm → Traefik → NFS → DNS → OAuth → first app), a guided idempotent
  installer [`deploy/install.sh`](deploy/install.sh), and a sample Traefik v3 edge
  [`deploy/examples/traefik-stack.yml`](deploy/examples/traefik-stack.yml).
- **SEO / AEO** (#13, #18) — Open Graph + Twitter Card tags with a branded 1200×630 PNG
  image, `SoftwareApplication` + `FAQPage` JSON-LD, `robots.txt`, `sitemap.xml`, and an
  `llms.txt` (answer-engine standard).
- **Optional Google Analytics 4** (#16) — a static gtag baked into the SPA at build time
  only when `KOYRA_GA_MEASUREMENT_ID` is set; **off by default**, so a self-hosted build
  ships no analytics and never inherits another instance's property.

### Fixed

- **Redis NFS volume** (#14) — `nocopy: true` on the Redis volume so Docker's first-use
  `/data` copy-up doesn't trip an NFS `root_squash` chown rejection (which otherwise left
  the service stuck at `0/1`).
- **Redis service name** (#19) — default `KOYRA_REDIS_HOST` to the fully-qualified
  `koyracloud_redis` instead of the bare `redis` alias, avoiding a DNS collision with the
  homelab's standalone redis once the control plane joined the `monitoring` overlay.

### Changed

- **Dependency cleanup** (#33, #34) — dropped three unused/avoidable dependencies with no
  behaviour change: `authlib` and `python-multipart` from the control plane (OAuth is plain
  `httpx`; nothing parses form data), and `axios` from the web app — replaced by a ~25-line
  native `fetch` wrapper that keeps the same `err.response` error shape callers rely on.
  Smaller image and a smaller JS bundle.
- **Front-end CSS dedup** (#35) — collapsed the bare text-button utility soup
  (`bg-transparent border-0 cursor-pointer`, repeated across 15 buttons) into a single
  `.linkbtn` class, matching the existing `.btn` / `.card` / `.input` convention. Purely
  presentational; no visual change.
- **CI on Node 24** (#36) — bumped every GitHub Action to its latest Node 24 major
  (`checkout` v7, `setup-node` v6, `setup-uv` v7, `docker/*` v4–v7), clearing the Node 20
  runtime deprecation warnings on each run.
- **CI lint gate** (#38) — added a `ruff` job that blocks build + deploy on lint failures,
  and cleaned up the pre-existing lint it surfaced (two unused imports in `monitor.py`, plus
  test-style fixes). Keeps unused imports / dead code from creeping back in.
- **Dead-code removal** (#39) — deleted three verified-unused items: the `deprovision()`
  Redis helper (redundant with `delete_app`'s inline teardown), the uncalled
  `CronScheduler.stop()`, and the never-read `redis_maxmemory` setting (Redis maxmemory is
  set in the deploy stack via `KOYRA_REDIS_MAXMEMORY`).
- **Open-source hygiene** (#13) — removed homelab-specific identifiers (node names,
  private IPs, the swarm-context name, a client domain, a personal ACME email) from the
  deploy templates and docs in favour of env vars / placeholders. Application source was
  already fully env-driven.
- **Docs/copy refresh** (#13, #15) — rewrote the landing, in-app Docs and blog copy to
  the current build-into-image architecture (per-app image → built-in registry → run on
  any node), and surfaced the GitHub repo across the nav, hero, CTA and footer.
- **Per-user app scoping** (#11) — clarified + tested the admin vs. invited-member access
  model (admins see every app; members see only the apps they own).
