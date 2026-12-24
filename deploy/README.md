# Deploying the koyracloud control plane

The control plane is a single Swarm service pinned to a manager node. It serves
the API + UI and drives the swarm via the mounted docker socket. All
instance-specific values live in `deploy/koyracloud.env` (gitignored).

## Prerequisites

For the minimum scope each credential below actually needs (fine-grained PAT scope,
exact Cloudflare token permissions, etc.), see [`docs/PERMISSIONS.md`](../docs/PERMISSIONS.md).

### 1. A Docker Swarm with Traefik
You need a swarm with Traefik as the edge: an external overlay network (default
`traefik_public`), an HTTPS entrypoint (`websecure`), and an ACME cert resolver
(`letsencrypt`) using the HTTP-01 challenge. Apps and the control plane attach to
that network and declare routers via deploy labels.

### 2. DNS
Point your control-plane host and a wildcard for app subdomains at your edge's
public IP:

| Type | Host         | Value                  |
|------|--------------|------------------------|
| A    | `koyracloud` | `<your server's IP>`   |
| A    | `*.apps`     | `<your server's IP>`   |

Traefik mints a per-host Let's Encrypt cert on first request.

### 3. Config
```bash
cp deploy/koyracloud.env.example deploy/koyracloud.env
$EDITOR deploy/koyracloud.env   # host, apps domain, public IP, allowlist, node…
```

Two values deserve care:

- **`KOYRA_DB_DIR`** — the control plane's SQLite DB must live on **local disk**
  on the control node (WAL mode is unsupported on NFS → intermittent
  `database is locked`, #67). Create the directory there once
  (`sudo mkdir -p /var/lib/koyracloud`) — swarm bind mounts do *not* auto-create
  host paths. Keep `KOYRA_BACKUP_DIR` pointed at the NFS so DB snapshots live
  off-node.
- **`KOYRA_CONTROL_NODE`** — a manager hostname exactly as `docker node ls`
  prints it. Empty renders a placement constraint that matches no node and the
  service silently never schedules.

### 4. The base buildpack image + the internal registry
Each deploy builds a **per-app image** and pushes it to an **internal registry**
that ships in the stack (a `registry:2` service). Apps are pulled from there and
run on any node — nothing is pinned.

- The base buildpack image (`python:3.12 + node:22 + git`) is the `FROM` for
  *generated* app images and serves static sites. Build it and push it into the
  instance registry with `bash deploy/runtime-image.sh`. `deploy.sh` and
  `install.sh` do it too. Run it with `--no-cache` now and then: each generated app
  gets the newer Node and OS packages on its next deploy. Python is pinned by digest in
  `runtime-image/Dockerfile`. An app with its own `Dockerfile` gets a
  newer base with **Rebuild** on its page.
  It's a build-time-only `FROM` — a **local-only** tag gets deleted by any
  `docker system prune` and every manifest build then fails with
  `pull access denied` (#66); from the registry, `docker build` re-pulls it on
  demand. Apps that ship their own `Dockerfile` don't use it.
- Leave `KOYRA_APP_NODE` empty and `KOYRA_RESOLVE_IMAGE_NEVER=0` so apps schedule
  anywhere and pull from the registry. `KOYRA_REGISTRY` defaults to
  `127.0.0.1:5000` (the registry on the ingress mesh); `KOYRA_BUILD_DIR` is a
  **local** path (not NFS) where the control plane clones + builds.
- Set `KOYRA_NFS_SERVER` to your NFS server IP so the registry's image store,
  the Redis AOF and app `persist:` dirs use Docker NFS-driver volumes (mounted
  per-node, no pinning) — `deploy.sh` then applies the
  `deploy/koyracloud-nfs.yml` overlay. Create both storage dirs on the export
  once: `<nfs>/koyracloud/registry` and `<nfs>/koyracloud/redis`. Leave it
  empty on a **single node**: registry + redis use plain local volumes and
  `persist:` dirs use bind mounts. (Multi-node *without* NFS is the one bad
  combo — a reschedule strands the data on the old node.)
- The registry is published on the ingress mesh so every node reaches it as
  `127.0.0.1:5000` — which also means port **5000 answers on every node's
  public interface, unauthenticated**. Firewall it from anything outside the
  swarm (see `SECURITY.md`).

### 5. Secrets (all EIGHT Docker secrets, created once)
```bash
python3 -c 'from cryptography.fernet import Fernet;print(Fernet.generate_key().decode())' \
  | tr -d '\n' | docker --context <ctx> secret create koyra_secret_key -
openssl rand -hex 32 | tr -d '\n' | docker --context <ctx> secret create koyra_session_secret -
# Shared secret for verifying GitHub push webhooks (push-to-deploy).
openssl rand -hex 32 | tr -d '\n' | docker --context <ctx> secret create koyra_webhook_secret -
printf '%s' '<github oauth client secret>' | docker --context <ctx> secret create koyra_github_client_secret -
printf '%s' '<github pat for cloning>'     | docker --context <ctx> secret create koyra_github_pat -
# Resend API key for email alerts — optional feature, secret still required
# (see the blank-secret note below).
printf '%s' '<resend api key>' | docker --context <ctx> secret create koyra_resend_api_key -
# Cloudflare for SaaS API token (Zone:SSL and Certificates:Edit + Zone:DNS:Read,
# scoped to your SaaS zone). Registers user custom domains as custom hostnames.
printf '%s' '<cloudflare for saas api token>' | docker --context <ctx> secret create koyra_cloudflare_api_token -
# Shared Redis admin password (the `default`/admin user). The control plane uses
# it to manage per-app ACL users. A blank secret disables the Redis bus — apps
# with `redis: true` then fail their deploy. Use a URL-safe value (no spaces).
openssl rand -hex 24 | tr -d '\n' | docker --context <ctx> secret create koyra_redis_admin_password -
```
> Secrets are immutable, and one attached to a running service can't be
> removed. Rotate in ONE service update via a temporary name, so the service
> never runs without the secret (the file path inside the container stays the
> same):
> ```bash
> docker --context <ctx> secret create koyra_github_client_secret_v2 - < new-secret.txt
> docker --context <ctx> service update \
>   --secret-rm koyra_github_client_secret \
>   --secret-add source=koyra_github_client_secret_v2,target=koyra_github_client_secret \
>   koyracloud_control-plane
> # re-create the canonical name with the new value: the stack file references
> # it, so the next `stack deploy` swaps back to it cleanly
> docker --context <ctx> secret rm koyra_github_client_secret
> docker --context <ctx> secret create koyra_github_client_secret - < new-secret.txt
> ```
> Never rotate `koyra_secret_key` (the Fernet master key) without re-encrypting
> stored app secrets.
> Every secret is declared `external: true`, so ALL EIGHT must exist before
> deploy — a missing one fails the deploy with `secret not found`. For optional
> features you aren't using (Cloudflare for SaaS, Resend), store a single
> space: `printf ' ' | docker --context <ctx> secret create koyra_resend_api_key -`
> — the control plane strips whitespace and treats it as "feature off" (some
> Docker versions reject zero-byte secrets, so a literal empty string may fail).

### 6. GitHub App (sign-in + private repos)
Register a **GitHub App** with callback `https://<your host>/api/auth/callback`,
setup URL `https://<your host>/new` (redirect on update), webhook off, and the
repository permission *Contents: Read-only*. Put the Client ID and the app slug
(`GITHUB_CLIENT_ID`, `GITHUB_APP_SLUG`) in `koyracloud.env` and the Client Secret
in the Docker secret above. Users then install the app on the repos they want to
deploy and pick them on the New app page; koyracloud clones with their read-only
token before falling back to the platform PAT. A plain OAuth App (no
`GITHUB_APP_SLUG`) gives sign-in only — see `docs/SELF-HOST-TUTORIAL.md` §7.

#### Switching an existing install from an OAuth App to a GitHub App
1. Register the GitHub App (`docs/SELF-HOST-TUTORIAL.md` §7 — by hand, or with
   `python3 deploy/register-github-app.py`, which drives GitHub's manifest flow
   and writes the client secret to a mode-600 file without printing it).
2. Put the App's client id and slug in `koyracloud.env` (`GITHUB_CLIENT_ID`,
   `GITHUB_APP_SLUG`); keep the old client id in a comment for rollback.
3. Rotate `koyra_github_client_secret` to the App's secret (recipe above) and,
   in the same `service update`, add `--env-add GITHUB_CLIENT_ID=<id>
   --env-add GITHUB_APP_SLUG=<slug>` — or run a full `stack deploy`.
   One control-plane restart; in-flight deploys are orphaned, so check none
   are running first.
4. Verify: `curl -sI https://<host>/api/auth/login` redirects with the new
   `client_id` and no `scope=`; `GET /api/github/repos` (signed in) returns
   `enabled: true`.
5. Tell users to sign out and back in once; sessions from before hold no token.
   The old OAuth App can be deleted on GitHub afterwards.

### 7. Custom domains via Cloudflare for SaaS (optional)
koyracloud serves users' *own* domains (DNS left at their registrar) by
registering them as Cloudflare for SaaS **custom hostnames**: the Cloudflare edge
mints + renews the TLS cert and routes to a fallback origin, so a user adds only
CNAMEs and never moves nameservers. Adding a domain in the UI calls the Cloudflare
API automatically and shows the records to add; `verify` polls the live cert
status. Leave `KOYRA_CLOUDFLARE_ZONE_ID` blank to keep the feature off — custom
domains then fall back to plain A-records → Traefik (section 2).

One-time, on the Cloudflare zone you'll register custom hostnames under (the
**SaaS zone**, e.g. `koyracloud.com`):

1. **SSL/TLS → Custom Hostnames → Enable Cloudflare for SaaS** (first 100 free).
2. **Turn on DCV Delegation** — gives a stable `<host>.<id>.dcv.cloudflare.com`
   target so users add the cert record once and never touch it again on renewal.
3. **Fallback Origin:** create a **proxied** DNS record (e.g. `origin.<zone>`)
   that reaches your edge — on the homelab it's a proxied CNAME into the
   Cloudflare Tunnel — then set it as the zone's *Fallback Origin*. Put the same
   hostname in `KOYRA_CLOUDFLARE_SAAS_ORIGIN`.
4. **Tunnel ingress (tunnel deployments only):** the tunnel must route *unknown*
   Host headers to Traefik, or custom hostnames 404 inside the tunnel. End the
   tunnel ingress with a catch-all → `https://traefik_traefik:443` (No TLS
   Verify). See the homelab `cloudflared` role README for the exact config.
5. Set `KOYRA_CLOUDFLARE_ZONE_ID` (zone → Overview) and create the
   `koyra_cloudflare_api_token` secret (section 5).

Each user then adds two CNAMEs at their registrar (both shown in the UI):

| Type  | Host                    | Value                                                 |
|-------|-------------------------|-------------------------------------------------------|
| CNAME | `<sub>`                 | your fallback origin (`KOYRA_CLOUDFLARE_SAAS_ORIGIN`) |
| CNAME | `_acme-challenge.<sub>` | `<full-host>.<dcv-id>.dcv.cloudflare.com`             |

The cert is validated over **DNS** through the `_acme-challenge` DCV-delegation
CNAME (Cloudflare controls that record and issues + auto-renews the cert) — *not*
over HTTP. HTTP-01 can't work behind a tunnel whose catch-all routes the
`/.well-known/acme-challenge/` path to the app (which 404s it), so koyracloud
registers custom hostnames with `ssl.method: txt`. Traefik does **not** mint a
Let's Encrypt cert for these hosts — Cloudflare terminates their TLS at the edge
and the app's SaaS-host router carries no cert resolver.

> Cert propagation lags the hostname going "Active" by a few minutes — a
> transient TLS `handshake failure` right after adding a domain is just the edge
> cert catching up; don't change anything.

#### Extra zones you own (`KOYRA_EXTRA_ZONES`)
For a product zone you own, such as `auditeasepro.com`, where each tenant gets a
chosen host like `acme.auditeasepro.com`, list the zone in `KOYRA_EXTRA_ZONES`
(comma-separated) and give it a **proxied** wildcard `*.<zone>` record that
reaches your edge (on the homelab, a proxied CNAME into the tunnel). A host
under a listed zone is then *in-zone*:

- an **admin** (or an admin's API token) may attach any such host; it becomes
  the app's primary domain, and the auto-subdomain keeps working as a fallback;
- it is **not** registered with Cloudflare for SaaS, and Traefik does not mint a
  cert for it: the edge serves the zone's cert;
- its DNS badge checks that it resolves to the same edge IPs as the zone's
  wildcard;
- the DNS record itself is the caller's job (the wildcard already routes every
  name, so most callers need none);
- **members** cannot attach a listed zone's apex or any host under it (they
  are reserved, like `*.<KOYRA_APPS_DOMAIN>`). An admin may attach the apex;
  the wildcard does not cover it, so it is registered with Cloudflare for SaaS
  like any other custom domain.

## Deploy
```bash
DOCKER_CONTEXT=<your swarm context> ./deploy/deploy.sh
```
Builds the image, loads it onto the manager, and deploys/force-rolls the stack.
The base stack needs only the Traefik network; `deploy.sh` layers on opt-in
overlays: `koyracloud-nfs.yml` when `KOYRA_NFS_SERVER` is set (NFS-backed
registry/redis storage), `koyracloud-redis-local.yml` when `KOYRA_REDIS_DIR` is
set (takes Redis back off NFS onto a host path and pins it — recommended
whenever the NFS server can reboot, see the file), and
`koyracloud-monitoring.yml` when `KOYRA_MONITORING=1` (joins an existing
`monitoring` overlay so Prometheus can scrape `/metrics` — see
`docs/MONITORING.md`), and `koyracloud-wildcard-cert.yml` when
`KOYRA_WILDCARD_CERT=1` (one `*.<apps domain>` cert for all app subdomains, so a
proxy in front can verify the origin cert; needs a DNS-01 resolver).

## Verify
```bash
curl -s https://<your host>/api/health        # {"status":"ok"}
docker --context <ctx> service logs -f koyracloud_control-plane
```

Something 0/1 or erroring? [`docs/TROUBLESHOOTING.md`](../docs/TROUBLESHOOTING.md)
maps the exact error messages to fixes.
