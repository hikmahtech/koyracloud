# Operations log — koyracloud.com

Dated notes on changes made to the hosted instance (koyracloud.com), as opposed
to the code. Newest first. Functional changes to the software are in
[`../CHANGELOG.md`](../CHANGELOG.md); this is the "what did we actually do to
the live system, and how do we undo it" record.

## 2026-12-12 — Issue #163: missed hourly uptime checks on koyracloud.com

**Why.** The weekly review of 2026-11-16 reported uptime of **98.2% over 168
hourly checks** (≈3 missed), average response 283 ms, last check up, cert valid
until 2027-01-08 — with no record of *when* the misses happened or what error
they returned. This entry documents what could and could not be established,
so the next weekly review has a baseline
([issue #163](https://github.com/hikmahtech/koyracloud/issues/163)).

**What the working copy could not do.** The missed hours and errors live in
a2-product's `site_checks` table (written by its `site_health` monitor), and
the cause lives in swarm logs on `baa`. Neither is reachable from a repo
working copy: no Postgres connection info, and `baa` (10.20.0.11) rejects the
copy's SSH attempts (publickey, no key). From here the site itself probes
clean (HTTP 200, ~72 ms, 2026-12-12). **The failed hours are therefore not yet
listed and the cause is not yet confirmed** — acceptance criterion 2's
fallback ("logs cannot establish it") applies until the steps below are run
from an authorized operator machine.

**To complete the diagnosis (run on an authorized host):**

1. List the missed hours and their errors:
   `SELECT at, status, error, ms FROM site_checks WHERE site='koyracloud.com'
   AND ok=false AND at > now() - interval '14 days';`
2. Classify each miss by error shape: ConnectError/ConnectTimeout → edge or
   node unreachable; HTTP 502/503 → no healthy control-plane task; HTTP 5xx
   from the control plane → app-level.
3. Correlate each failed hour on the swarm (`docker --context swarm-baa …`):
   `docker service ps koyracloud_control-plane --no-trunc` (task restarts/rolls),
   `docker service logs koyracloud_control-plane` and the Traefik service around
   those windows, node-reboot evidence (`uptime`, `journalctl --list-boots`),
   homelab-gitops image-roll history, and Grafana blackbox +
   `up{job="koyracloud"}` history (see `MONITORING.md`).

**Most probable cause (pending the correlation above).** Infrastructure,
outside the app — almost certainly the known homelab power fault rebooting a
node, or a brief control-plane task restart. Reasoning: the control plane is a
single replica pinned to the manager (`deploy/koyracloud-stack.yml:118,121`)
and its rollouts are `order: start-first` with `failure_action: rollback`
(:147-149), so a normal deploy never takes the site down; a 283 ms average and
an up last check argue against app-level 5xx; scattered single-hour misses
(~3 in 168) match node restarts, which the power fault causes on a schedule
(see `SILENT-FAILURE-AUDIT.md`). If step 3 instead shows app 5xx, treat it as
an app bug in `control-plane/koyracloud/app.py`.

**Follow-up.** Post the failed hours + errors (criterion 1) and the named
cause (criterion 2) in issue #163 once steps 1–3 run. Criterion 3 is satisfied
by the escape hatch if the cause is documented as outside the app; otherwise
target ≥99.5% over the next 168 checks.

## 2026-09-02 — GitHub App sign-in, app members, avri-solva

**Why.** A user's private repo (`FaheemShk/Avri`, app 20) failed to deploy with
`Repository not found`: every clone used the one platform PAT (`arshadansari27`),
and sign-in was identity-only. Wanted: Vercel-style read-only access that the
user grants on their own repos.

**Code shipped** (both live via the CI deploy):

- [#116](https://github.com/hikmahtech/koyracloud/pull/116) — GitHub App sign-in.
  With `GITHUB_APP_SLUG` set, the login token is kept per user (Fernet, refreshed
  on expiry), `GET /api/github/repos` lists the repos the user installed the App
  on, the New-app page gets a picker, and clones try `KOYRA_GIT_TOKEN` → the
  owner's App token → the platform PAT (one retry on the PAT).
- [#118](https://github.com/hikmahtech/koyracloud/pull/118) — app **members**
  (teammates who see and operate an app; owner/admin manage delete + members),
  plus a deploy-log hint for `X: not found` after `npm ci` when
  `NODE_ENV=production` is in the manifest env (devDependencies skipped).

**Instance changes.**

1. Registered GitHub App **`koyracloud`** (app id 4808423, owner org `hikmahtech`,
   client id `Iv23livi4narFgJv1Rsp`, permissions Contents: read + Metadata: read,
   webhook inactive, setup URL `/new`). Done through the manifest flow with the
   script that became `deploy/register-github-app.py`; the client secret never
   touched a terminal.
2. `deploy/koyracloud.env` on the operator machine: `GITHUB_CLIENT_ID` swapped to the
   App's, `GITHUB_APP_SLUG=koyracloud` added. The previous OAuth App client id
   (`Ov23liD2lsWQLXJHOtIQ`) is kept in a comment for rollback; that OAuth App still
   exists on GitHub and can be deleted.
3. Client secret rotated with the `_v2` recipe (`deploy/README.md` §5): the
   service now mounts Docker secret `koyra_github_client_secret_v2` at
   `/run/secrets/koyra_github_client_secret`; the canonical
   `koyra_github_client_secret` was re-created with the same value so the next
   `stack deploy` swaps back to it. Env added in the same `service update`
   (`GITHUB_CLIENT_ID`, `GITHUB_APP_SLUG`). One restart, nothing in flight.
4. Verified: `/api/auth/login` redirects with the new client id and no `scope=`;
   `/api/github/repos` returns `enabled: true`; boot log clean.

**Rollback.** `docker service update --secret-rm koyra_github_client_secret_v2
--secret-add <old secret> --env-add GITHUB_CLIENT_ID=Ov23liD2lsWQLXJHOtIQ
--env-rm GITHUB_APP_SLUG koyracloud_control-plane` — but the old client secret
was destroyed with the old Docker secret, so rollback means generating a new
secret on the old OAuth App first. Stored user tokens are harmless if the slug is
unset (never read).

**avri-solva (app 20, `Solvatech-in/Avri`, owner `arshadansari27`).** Deploy
#487 died at `npm run build` with `sh: 1: tsc: not found`: the manifest's
`NODE_ENV: production` reaches `npm ci` as a build arg and devDependencies are
skipped. Fixed in the repo ([Solvatech-in/Avri#2](https://github.com/Solvatech-in/Avri/pull/2),
`npm ci --include=dev`); deploy #489 is live, `/health` 200. `PUBLIC_BASE_URL`
env override set to the app's real host. Members added: `faheemshk`, `ezad9029`,
`kamdipravin4120`, `rolishri26` (the last two are not on the allowlist yet).
Open: the app's API keys and `DATABASE_URL` were entered as plain env vars, not
Secrets — move them if that matters.

**What users see.** Sessions stay valid. On next sign-in, one GitHub consent
screen for the App. Private repos are opt-in: New app → "Add or manage repos on
GitHub" → install the App on the repos to deploy. Sessions from before the switch
hold no token until the user signs out and in.
