# Permissions & access

What the control plane actually touches, and the minimum grant for each — for
operators who want to scope credentials down before exposing this to the
internet. Every claim below is tied to the code path that uses it; nothing
here is aspirational. See [`SECURITY.md`](../SECURITY.md) for the threat model
this all sits inside (single-operator, trusted code) and
[`deploy/README.md`](../deploy/README.md) §5 for how each secret is created.

## 1. Docker socket — root-equivalent, no lesser scope works

`/var/run/docker.sock` is bind-mounted into the control-plane container
(`deploy/koyracloud-stack.yml`) from a manager node. `docker_ctl.CLIDockerControl`
shells out to the `docker` CLI against it for:

| Use | Docker command | Code path |
|---|---|---|
| Build a per-app image | `docker build` | `deployer._run_deploy` → `docker.image_build` |
| Tag it `:latest` | `docker tag` | `docker.image_tag` |
| Push to the internal registry | `docker push` | `docker.image_push` |
| Deploy/update the app's stack | `docker stack deploy` | `docker.deploy` |
| Tear an app down | `docker stack rm` | `docker.remove` (`delete_app`) |
| Read live replica/task state | `docker service inspect`, `docker service ps` | `docker.service_status` (deploy convergence, `/api/apps/{id}/status`) |
| List every service's replica counts | `docker service ls` | `docker.services_overview` (dashboard status dots, 5s cache) |
| Tail runtime logs | `docker service logs` | `docker.service_logs` |
| Run a cron job to completion | `docker service create --mode replicated-job`, then `docker service rm` | `scheduler.launch` → `docker.run_job` / `remove_service` |

**Be honest about what this means:** deploying and updating Swarm services is
the core of the product, so the socket grant has to include service create/
update. That alone is already root-equivalent on the node — a service spec can
set `privileged: true` or bind-mount `/` from the host, and nothing in the
Docker API validates against that. A **docker-socket-proxy** (endpoint-category
allow-listing, e.g. `tecnativa/docker-socket-proxy`) doesn't change this: it
gates *which* endpoints a caller may hit (`SERVICES`, `BUILD`, `IMAGES`,
`DISTRIBUTION`, `TASKS`, `NETWORKS`, `SECRETS`-read — koyracloud needs all of
these, since `docker stack deploy` alone touches most of them), not what a
permitted request's body contains. Since `SERVICES` write is non-negotiable
here, a proxy narrows the *attack surface* (fewer engine features reachable if
the process is compromised some other way) but not the *ceiling* (a compromised
control plane can still root the node either way). Treat "mounts the socket"
as "is root on that node," full stop, and mitigate at the placement layer
instead: run it on a manager you'd tolerate losing, keep it off nodes holding
anything more sensitive, and lean on the auth allowlist (§10) to keep untrusted
people from reaching it at all.

## 2. GitHub PAT (`koyra_github_pat`) — clone auth only

`deployer.git_clone` passes the token as an `http.extraHeader: Authorization:
Basic base64(x-access-token:<token>)` git config arg (`_auth_args`) — kept out
of argv/process listings and scrubbed from any error message
(`msg.replace(settings.github_pat, "***")`). It is used for exactly one thing:
authenticating `git clone` / `fetch` / `pull` over HTTPS against private repos.

- **Fine-grained token:** `Contents: Read-only`, scoped to the specific repos
  you'll deploy from. Nothing else is read or written through this token.
- **Classic token:** `repo` (fine-grained doesn't have a narrower classic
  equivalent for cloning).
- **Public-repo-only instance:** leave `koyra_github_pat` blank. `_auth_args`
  returns no header when the token is empty, so cloning falls back to
  anonymous HTTPS, which works fine for public repos.
- **Someone else's private repo:** the platform PAT only sees repos its owner
  can see. With a GitHub App configured (§3) the app owner installs the App on
  the repo and their own read-only token is used instead. Failing that, an app
  secret named `KOYRA_GIT_TOKEN` (their own fine-grained PAT, `Contents:
  Read-only`, scoped to that repo) is popped out of the secret set before the
  stack is rendered, so it is used for the clone only and never reaches the
  container's environment. Clone credentials are tried most-specific first:
  `KOYRA_GIT_TOKEN` (wins outright) → the owner's GitHub App token → the
  platform PAT, with one retry on the PAT when the owner's token cannot see
  the repo. A clone that fails with `Repository not found` gets a hint in the
  deploy log pointing at all three options.

## 3. GitHub App — login identity, plus the user's own read-only repo access

Sign-in goes through the GitHub App's OAuth (`GITHUB_CLIENT_ID` / secret). The
callback (`auth.exchange_code`) fetches `GET /user` and reads a single field:
`login`. No email, no org membership.

When `GITHUB_APP_SLUG` is set the login token is a GitHub App **user token**:
it can do only what the App is allowed (*Contents: Read-only*, *Metadata*) on
only the repos **that user** has installed the App on — the user picks those on
GitHub, koyracloud never widens them. `github.store_token` keeps it Fernet-
encrypted on the `users` row (with its refresh token and expiry); it is used for
two things: `GET /api/github/repos` (the New app picker, via
`/user/installations`) and cloning that user's apps (`deployer._run_deploy`,
tried before the platform PAT, never injected into a container). A user who
uninstalls or revokes the App cuts koyracloud off immediately — GitHub
evaluates the installation on every request.

With a plain OAuth App (no slug) `auth.authorize_url` requests scope
`read:user` only and the token is discarded, exactly as before.

## 4. Webhook secret (`koyra_webhook_secret`) — HMAC verification

`POST /api/webhooks/github` is unauthenticated but signature-gated:
`webhooks.verify_signature` does a constant-time HMAC-SHA256 check of GitHub's
`X-Hub-Signature-256` header against the raw request body. Only `push` and
`workflow_run` (completed+success) events map to a deploy
(`webhooks.deploy_target`); anything else, or a bad signature, is rejected
(401) or ignored. A blank secret makes `verify_signature` always return
`False` — the endpoint stays up but nothing it receives is trusted.

## 5. Cloudflare for SaaS token — scoped to the SaaS zone only

`cloudflare.py` calls exactly these endpoints, all under one zone
(`/zones/{zone_id}/...`):

| Call | Endpoint |
|---|---|
| Find / create a custom hostname | `GET`/`POST /custom_hostnames` |
| Poll cert status | `GET /custom_hostnames/{id}` |
| Remove on domain delete | `DELETE /custom_hostnames/{id}` |
| Zone's DCV delegation id | `GET /dcv_delegation/uuid` |

Required permission: **Zone → SSL and Certificates → Edit**, scoped to the one
SaaS zone (Zone Resources → Specific zone). **No DNS permission is needed** —
koyracloud never calls the DNS records API; `cloudflare.records_for` only
*computes* the CNAME values (`customer_records`) for the UI to show the user,
who adds them at their own registrar. Leave `KOYRA_CLOUDFLARE_ZONE_ID` blank
(or the token unset) to keep the whole feature off: `Cloudflare.configured` is
`False` and every method short-circuits to a no-op.

## 6. Resend key (`koyra_resend_api_key`) — email alerts only

`notifier.send_email` posts to `https://api.resend.com/emails` for deploy
live/failed, down/recovered alerts, the admin test-email button, and new
waitlist-signup notices. A blank key makes `send_email` return `False`
immediately — every caller already treats that as "notification skipped,"
never a hard failure.

## 7. Redis admin password (`koyra_redis_admin_password`)

Authenticates as the `default` user against the shared Redis instance the
control plane owns. Used only to run `ACL SETUSER` / `ACL DELUSER`
(`redisbus.RedisClientAdmin`), provisioning one scoped ACL user per app
(`~<app>:*` keys and channels, `+@all -@dangerous -@admin` — no `FLUSHALL`, no
reading another app's keyspace) on deploy, and dropping it on app delete. A
blank password disables the bus entirely: `redisbus.provision` raises loudly
if a manifest sets `redis: true`, and the `/metrics` Redis-reachability probe
is skipped (`app.py`'s `metrics_endpoint` only passes `_redis_ping` through
when the password is set — otherwise `redis_ping=None`).

## 8. Filesystem

| Var | Where | What touches it |
|---|---|---|
| `KOYRA_DB_DIR` | **Local disk** on the control node | The SQLite DB (WAL mode — unsupported on NFS, `#67`). Bind-mounted `/data`. |
| `KOYRA_NFS_BASE` | NFS export, mounted at the *same path* in the container | The control plane pre-creates each app's `persist:` directory here (`(nfs_base/app_name/d).mkdir(...)` in `deployer._run_deploy`) so the NFS-driver volume's device path resolves; app containers then mount their own subpath directly, not through the control plane. |
| `KOYRA_BUILD_DIR` | **Local disk** on the control node, never NFS | Scratch space for each deploy: `git_clone` checks out the repo here, `docker build` uses it as context, and it's `shutil.rmtree`'d in `_run_deploy`'s `finally` block once the image is pushed. |

## 9. Network exposure

- **Internal registry, port 5000, every node** — `registry:2` is published on
  the Swarm ingress mesh so any node can `docker pull 127.0.0.1:5000/...`, but
  the ingress mesh binds `0.0.0.0:5000` on *every* node, and the registry has
  no auth in front of it. Firewall 5000 from anything outside the swarm — see
  [`SECURITY.md`](../SECURITY.md) and tracking issue
  [#71](https://github.com/hikmahtech/koyracloud/issues/71) for a real fix.
- **`/metrics` stays off the public router** — the Traefik label
  ``!PathPrefix(`/metrics`)`` (`koyracloud-stack.yml`) blocks it at the edge;
  Prometheus reaches it only in-cluster over the `monitoring` overlay
  (`docs/MONITORING.md`). It's unauthenticated by design, so this exclusion is
  load-bearing, not cosmetic.
- **Ports 80/443** aren't opened by the control plane's own stack at all —
  they belong to whatever Traefik edge you deploy separately (see
  `deploy/examples/traefik-stack.yml`), a prerequisite this repo doesn't own.

## 10. Auth model

Access is a fail-closed allowlist, not a role system. `KOYRA_ALLOWED_LOGINS`
(comma-separated GitHub logins, env-configured) are **admins**: always allowed
in, and the only ones who can manage the invite list, the waitlist, and the
test-email button. An empty allowlist denies *everyone*, including whoever set
it up (`auth.is_allowed` — no logins in the list, no access). **Invited
members** are a separate, admin-managed set stored in the `allowed_users` DB
table (added/removed via `/api/allowed-users`, admin-only); they can sign in
and use the dashboard but can't touch access control. Every authenticated
route checks `is_admin(login) or is_member(login)`; app-scoped routes add a
second check, `can_see(app, login)`: the app's owner, an admin, or a login in
the app's **members** list (`app_members` table, managed from the Settings tab
via `/api/apps/{id}/members`). Members operate the app (deploy, env, secrets,
domains, logs); deleting it, changing its members, and changing its repository
URL is owner/admin only (`get_app_or_404(..., manage=True)` → 403) — repointing
an app at another repo is how different code reaches a live service, so it sits
on the owner's side of the line. Only a signed-in
admin can give an app to another owner (`PUT /api/apps/{id}/owner`), and only
to a login that may sign in. Anyone else gets 404, never 403,
so app existence isn't leaked. Membership grants nothing platform-wide: a
member still has to be on the allowlist to sign in at all.

**Service tokens** (`api_tokens` table) let scripts call the API with
`Authorization: Bearer koyra_…` instead of a session cookie. An admin signed in
on the Team page creates one (`POST /api/tokens`) and sees its value once; only
its sha256 is stored. `current_login` resolves a bearer token to the identity
`token:<name>`. The token works for as long as it is not revoked or expired and
the admin who created it is still in `KOYRA_ALLOWED_LOGINS`. A bad, expired or
revoked token is a 401, even with `KOYRA_DEV_LOGIN` set. Apps a token creates
are owned by `token:<name>`; names are never reused, revoked tokens included.
Tokens cannot create, list, change or revoke tokens, nor invite or remove members
(only a signed-in admin can), so a leaked token cannot mint a replacement for
itself or leave behind a login that outlives its revocation. The token is accepted only
in the header, never in the query string, so it stays out of access logs; the
control plane logs a token's name on create, on a change of expiry and on revoke, never its value.

An expiry is optional for every scope: 1 to 3650 days, or none. For a `read` token
`expires_in_days` must be sent, `null` for none, so that a forgotten field does not mean "never". A signed-in admin can change it later
on the Team page (`PATCH /api/tokens/{id}` with `expires_in_days`, `null` for none). A new expiry also
makes an expired token work again; a revoked one stays revoked.

Every token has a **scope**, chosen when it is made (there is no default):

- `admin`: acts as an admin. Tokens made before scopes existed are `admin`
  tokens and work as before.
- `read`: for monitoring and AI tools. It can call
  only the routes listed in `auth.TOKEN_SCOPES`: the app list and details,
  status, uptime, workers, cron jobs and runs, deploys, and logs. Everything
  else is a 403, whether it is a read or a write.

A `read` token cannot see env values, secret names, members, notification
emails, analytics, domains, the invite list, the waitlist or other tokens. It is
not an admin (`is_admin` is false), so it is refused again behind the route list.
A new API route is closed to it until someone adds the route to the list, and
`tests/test_token_scopes.py` fails until the route is classified.

A `read` token can be limited to some apps (`app_ids`). Other apps are a 404. If
all its apps are deleted it sees none; it does not fall back to all of them.

What a `read` token gets is also trimmed. A login inside a repo URL
(`https://user:token@host/...`) is removed; admins and the dashboard still see
the stored URL, because the Settings form sends it back on save. A log response
holds at most the newest 200 lines and 12,000 characters, and says when it was
cut.

**Limits**, per token: `read` gets 120 calls a minute, and of those 20 log reads
a minute and 200 a day (UTC). `admin` gets 600 calls a minute. Bad, expired or
revoked tokens get 10 tries a minute per client IP. Over the limit is a 429 with
`Retry-After`. The counts are in memory, so a control-plane restart resets them.

**Audit.** Each token call writes one line to the control plane's log: token
name, method, route, status, ids, time taken and client IP, never the token or
the query string. Refused calls and writes are also stored (`api_token_events`,
newest 5,000 of each kind per token) and shown on the Team page. A refused call from a `read`
token means a bug or an attack.

**Known values are hidden in logs.** In deploy, runtime, worker and cron logs and
in task errors, the control plane replaces the app's secrets, Redis password and
repo login, and its own credentials, with `[redacted:NAME]`. It also catches them
URL-encoded, in base64 or inside JSON. Plain env values stay for people and
`admin` tokens, who can read them anyway. A `read` token gets those hidden too,
gets `[redacted]` without the name, and never sees a login inside a URL. The same
full redaction runs on failure emails and on the `notify.on_failure` webhook.
It is not a guarantee. It misses values shorter than 8 characters, values
changed since the log was written, values cut in half where a stored log was cut,
and anything the platform never stored.

**Logs can hold private text**: whatever the app prints, and whatever visitors
send it. Treat a `read` token as able to see it. Leave an app off the token's
list if that is not acceptable.

---

The Docker secrets not covered above — `koyra_secret_key` (Fernet master key
for app-secret encryption at rest) and `koyra_session_secret` (signs the
session cookie) — are locally-generated entropy with no external access of
their own; see `deploy/README.md` §5 for how all eight are created.
