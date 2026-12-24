"""FastAPI application factory for the koyracloud control plane."""
from __future__ import annotations

import datetime as dt
import html
import json
import logging
import os
import secrets as _secrets
import socket
import threading
import time
from pathlib import Path
from typing import Callable

import httpx
from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, StreamingResponse
from sqlalchemy import func, or_
from sqlalchemy.orm import object_session

from koyracloud import (analytics, audit, auth, github, metrics as kmetrics, monitor,
                        notifier, redact, redisbus, scheduler, webhooks)
from koyracloud.ratelimit import RateLimiter
from koyracloud.cloudflare import Cloudflare
from koyracloud.config import DEV_SESSION_SECRET as _DEV_SESSION_SECRET, Settings, get_settings
from koyracloud.crypto import CryptoBox
from koyracloud.db import Database
from koyracloud.deployer import (ACTIVE_STATUSES, LIVE_IMAGE, Deployer, _aware, fail_orphaned_deploys,
                                 is_in_flight, snapshot_active_deploys)
from koyracloud.docker_ctl import (LOG_CUT_NOTICE, CLIDockerControl, DockerControl,
                                   DockerUnavailable)
from koyracloud.models import (AllowedUser, ApiToken, ApiTokenEvent, App, AppAnalytics, AppLocalData, AppMember,
                                AppNotify, AppPin, AppRedis, CronJob, CronRun, Deploy,
                                Domain, DomainCert, EnvVar, Hit, Secret, User,
                                Waitlist)
from koyracloud.schemas import (AllowedUserIn, ApiTokenExpiryIn, ApiTokenIn, AppCreate, AppOut, AppUpdate,
                                DeployOut, DeployTrigger, DnsRecord, DomainIn,
                                DomainOut, EnvVarIn, AnalyticsIn, NotifyIn, RollbackRequest, SecretIn,
                                WaitlistIn, strip_url_login, utc_iso)
from koyracloud.stack_render import auto_subdomain, worker_service_name

import re as _re

WEB_DIST = Path(os.environ.get(
    "KOYRA_WEB_DIST", str(Path(__file__).resolve().parents[2] / "web" / "dist")))
TERMINAL = {"live", "failed", "rolled_back", "superseded"}
SSE_END_GRACE = 15.0           # how long that stream waits for the lines after the final status
SSE_KEEPALIVE_SECONDS = 15.0   # idle time before the deploy log stream sends a comment
# A label nobody creates, so ``<probe>.<zone>`` resolves through the zone's
# wildcard record: the edge IPs every proxied host in that zone shares.
_WILDCARD_PROBE = "koyra-wildcard-probe"
_EMAIL_RE = _re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
# The most one log response gives a scoped token. Such a token feeds an AI model
# that is paid by the character, so the bill is capped here, not in the client.
SCOPED_LOG_LINES = 200
SCOPED_LOG_CHARS = 12_000
# Calls a minute per token, and the lower limits on log reads that keep the bill
# down. Counted in memory: a restart of the control plane starts them again.
ADMIN_CALLS_PER_MINUTE = 600
SCOPED_CALLS_PER_MINUTE = 120
SCOPED_LOG_READS_PER_MINUTE = 20
SCOPED_LOG_READS_PER_DAY = 200
BAD_TOKENS_PER_MINUTE = 10          # per client IP
TOKEN_EVENTS_KEPT = 5000            # per token, for refused calls and writes each
TOKEN_EVENTS_SHOWN = 20             # the same, on the Team page
UNKNOWN_TOKEN = "?"                 # never a real name: names are slugs


def cut_log(text: str) -> str:
    """The newest part of a log, notice included, within the limits above."""
    lines = text.splitlines()
    if len(lines) <= SCOPED_LOG_LINES and len(text) <= SCOPED_LOG_CHARS:
        return text
    tail = "\n".join(lines[-(SCOPED_LOG_LINES - 1):])
    return LOG_CUT_NOTICE + tail[-(SCOPED_LOG_CHARS - len(LOG_CUT_NOTICE)):]


def _ensure_sqlite_dir(db_url: str) -> None:
    prefix = "sqlite:///"
    if db_url.startswith(prefix):
        path = Path(db_url[len(prefix):])
        if path.parent and not path.is_absolute():
            path.parent.mkdir(parents=True, exist_ok=True)


def _check_startup_crypto(settings: Settings, db: Database, crypto: CryptoBox) -> None:
    """Refuse to serve with a signing key anyone can guess, and never pretend
    an ephemeral encryption key is fine once real secrets exist.

    ``itsdangerous`` accepts an empty signing key without complaint, and the
    unset default is a constant published in this repo. Either way every
    session cookie is forgeable by anyone who knows an allowed GitHub login —
    and until now the control plane booted, logged nothing and looked healthy.
    Local dev skips OAuth entirely via KOYRA_DEV_LOGIN, so the default stays
    usable there.
    """
    if not settings.dev_login and (
            not settings.session_secret
            or settings.session_secret == _DEV_SESSION_SECRET):
        raise RuntimeError(
            "KOYRA_SESSION_SECRET is empty or still the built-in dev value, so "
            "session cookies are forgeable by anyone who knows a login in "
            "KOYRA_ALLOWED_LOGINS. Set it (see deploy/koyracloud.env.example), "
            "or set KOYRA_DEV_LOGIN to run without OAuth locally.")

    if not crypto.ephemeral:
        return
    # An empty KOYRA_SECRET_KEY means a throwaway Fernet key: stored secrets
    # can no longer be decrypted and new ones die at the next restart. Fine on
    # a scratch dev DB, never fine once the DB actually holds secrets.
    with db.session() as s:
        has_secrets = s.query(Secret.id).first() is not None
    if has_secrets:
        raise RuntimeError(
            "KOYRA_SECRET_KEY is empty but this database already holds "
            "encrypted secrets. Starting would generate a throwaway key and "
            "make every one of them undecryptable. Set KOYRA_SECRET_KEY to the "
            "key they were encrypted with.")
    logging.warning(
        "KOYRA_SECRET_KEY is empty: using an ephemeral encryption key. "
        "Secrets stored now will not survive a restart.")


def create_app(
    *,
    settings: Settings | None = None,
    db: Database | None = None,
    docker: DockerControl | None = None,
    deployer: Deployer | None = None,
    cloudflare: Cloudflare | None = None,
    run_async: bool = True,
) -> FastAPI:
    settings = settings or get_settings()
    _ensure_sqlite_dir(settings.db_url)
    db = db or Database(settings.db_url)
    db.create_all()
    crypto = CryptoBox(settings.secret_key)
    _check_startup_crypto(settings, db, crypto)
    docker = docker or CLIDockerControl(resolve_image_never=settings.resolve_image_never)
    deployer = deployer or Deployer(settings=settings, docker=docker, crypto=crypto)
    cloudflare = cloudflare or Cloudflare(settings)

    # Disable FastAPI's built-in Swagger/OpenAPI routes so the SPA owns /docs.
    app = FastAPI(title="koyracloud", docs_url=None, redoc_url=None, openapi_url=None)

    def schedule(deploy_id: int) -> None:
        if run_async:
            threading.Thread(target=deployer.run_deploy, args=(db, deploy_id),
                             daemon=True).start()
        else:
            deployer.run_deploy(db, deploy_id)

    def launch_cron(cron_job_id: int) -> int | None:
        """Start a cron job now. The run is recorded before this returns its id;
        None means there was nothing to run."""
        opened = scheduler.open_run(db, settings, crypto, cron_job_id)
        if opened is None:
            return None
        args = (db, docker, settings, cron_job_id, *opened, notify_event)
        if run_async:
            threading.Thread(target=scheduler.finish_run, args=args, daemon=True).start()
        else:
            scheduler.finish_run(*args)
        return opened[0]

    def notify_event(app_id: int, event: str, detail: str = "", topic: str = "deploy") -> bool:
        """Resolve recipient + app info and send an email (fire-and-forget). A
        newer alert on the same ``topic`` cancels the retries of an older one.
        Returns False when there is nowhere to send it."""
        with db.session() as s:
            obj = s.get(App, app_id)
            if obj is None:
                return False
            n = obj.notify
            to = (n.notify_email if n and n.notify_email else "") or settings.default_notify_email
            name = obj.name
            primary = next((d for d in obj.domains if d.is_primary), None) \
                or (obj.domains[0] if obj.domains else None)
            host = primary.host if primary else ""
        if not to or not settings.resend_api_key:
            return False
        threading.Thread(target=notifier.notify,
                         args=(settings, to, event, name, detail, host),
                         kwargs={"stats": deployer.alerts,
                                 "alert": deployer.alerts.begin(app_id, topic)},
                         daemon=True).start()
        return True

    if deployer.on_event is None:
        deployer.on_event = lambda aid, ev, detail, host: notify_event(aid, ev, detail)

    def _redeploy_if_live(s, obj: App) -> int | None:
        """Queue a redeploy when routing changes so Traefik re-renders the
        Host(...) rule. Only when the app already has a live service — a
        never-deployed app picks the change up on its first real deploy.

        Returns the new deploy id (caller schedules it after commit) or None.
        """
        if not any(d.status == "live" for d in obj.deploys):
            return None
        # A new route is no reason to change what runs.
        dep = Deploy(app_id=obj.id, ref=obj.branch, status="pending", image=LIVE_IMAGE)
        s.add(dep)
        s.flush()
        return dep.id

    # ----- auth -----------------------------------------------------------
    def is_admin(login: str) -> bool:
        if login.startswith(auth.TOKEN_IDENTITY_PREFIX):
            return isinstance(login, auth.TokenLogin) and login.scope == auth.ADMIN_SCOPE
        if settings.dev_login and login == settings.dev_login:
            return True
        return auth.is_allowed(login, settings.allowed_logins)

    def _token_problem(t: ApiToken) -> str:
        """Why this token is refused whatever it calls, or ""."""
        if t.revoked_at is not None:
            return "invalid or revoked token"
        if t.scope != auth.ADMIN_SCOPE and t.scope not in auth.TOKEN_SCOPES:
            return "token has no valid scope"
        if t.expires_at is not None and _aware(t.expires_at) <= dt.datetime.now(dt.timezone.utc):
            return "token expired"
        return ""

    def _is_scoped_token(login: str) -> bool:
        return login.startswith(auth.TOKEN_IDENTITY_PREFIX) and not is_admin(login)

    _admin_rl = RateLimiter(ADMIN_CALLS_PER_MINUTE, 60)
    _scoped_rl = RateLimiter(SCOPED_CALLS_PER_MINUTE, 60)
    _log_minute_rl = RateLimiter(SCOPED_LOG_READS_PER_MINUTE, 60)
    _log_day_rl = RateLimiter(SCOPED_LOG_READS_PER_DAY, 86400)
    _bad_token_rl = RateLimiter(BAD_TOKENS_PER_MINUTE, 60)

    def _spend(limiter: RateLimiter, key: str, what: str) -> None:
        if not limiter.allow(key):
            raise HTTPException(status_code=429, detail=f"rate limited: {what}",
                                headers={"Retry-After": str(limiter.retry_after())})

    def _limit_calls(t: ApiToken, request: Request) -> None:
        if t.scope == auth.ADMIN_SCOPE:
            return _spend(_admin_rl, t.name, "too many calls")
        _spend(_scoped_rl, t.name, "too many calls")
        if getattr(request.scope.get("route"), "path", None) in auth.LOG_ROUTES:
            _spend(_log_minute_rl, t.name, "too many log reads this minute")
            _spend(_log_day_rl, t.name, "too many log reads today")

    def _store_token_event(call: dict) -> None:
        """Keep refused calls and writes. A 429 is not stored: a client in a loop
        must not turn into a stream of database writes."""
        refused = call["status"] in (401, 403)
        if (call["token"] == UNKNOWN_TOKEN or call["status"] == 429
                or not (refused or call["method"] != "GET")):
            return
        try:
            with db.session() as s:
                s.add(ApiTokenEvent(
                    token_name=call["token"], method=call["method"], route=call["route"],
                    status=call["status"], client_ip=call["ip"][:64],
                    reason=call["reason"] or ("not allowed" if refused else "")))
                s.flush()
                # Refused calls and writes apart: a flood of refusals must not
                # push out the record of a write.
                mine = s.query(ApiTokenEvent).filter_by(token_name=call["token"]).filter(
                    (ApiTokenEvent.reason != "") == refused)
                oldest = (mine.order_by(ApiTokenEvent.id.desc())
                          .offset(TOKEN_EVENTS_KEPT - 1).first())
                if oldest is not None:
                    mine.filter(ApiTokenEvent.id < oldest.id).delete(
                        synchronize_session=False)
                s.commit()
        except Exception as e:  # noqa: BLE001 — the call itself is already answered
            logging.warning("could not store an api token event: %s", type(e).__name__)

    app.add_middleware(audit.TokenAudit, store=_store_token_event)

    def _check_scope(scope: str, request: Request) -> None:
        """Default deny: a scoped token reaches only the routes in its list."""
        route = getattr(request.scope.get("route"), "path", None)
        if ((request.method, route) not in auth.TOKEN_SCOPES[scope]
                or (scope == "read" and request.method != "GET")):
            request.state.token_reason = "not in scope"
            raise HTTPException(status_code=403, detail="this token may not do that")

    def _token_login(token: str, request: Request) -> str:
        """Resolve a bearer token to ``token:<name>`` and check that it may make
        this call. Every authenticated route comes through here. Never log
        ``token``."""
        now = dt.datetime.now(dt.timezone.utc)
        ip = _client_ip(request)
        request.state.token_name, request.state.token_ip = UNKNOWN_TOKEN, ip
        hashes = [auth.hash_api_token(token, scope)
                  for scope in (auth.ADMIN_SCOPE, *auth.TOKEN_SCOPES)]
        with db.session() as s:
            t = s.query(ApiToken).filter(ApiToken.token_sha256.in_(hashes)).first()
            problem = _token_problem(t) if t is not None else "invalid or revoked token"
            if t is not None:
                request.state.token_name = t.name
            if not problem and t.token_sha256 != auth.hash_api_token(token, t.scope):
                problem = "token has no valid scope"   # the scope column was changed
            if problem:
                request.state.token_reason = problem
                _spend(_bad_token_rl, ip, "too many bad tokens")
                raise HTTPException(status_code=401, detail=problem)
            _limit_calls(t, request)
            last = t.last_used_at
            # At most one write a minute per token: every write takes SQLite's
            # write lock (#127), and a script polling a deploy calls often.
            if last is None or now - _aware(last) > dt.timedelta(minutes=1):
                t.last_used_at = now
                s.commit()
        if not t.created_by or not is_admin(t.created_by):
            request.state.token_reason = "its creator is no longer an admin"
            raise HTTPException(status_code=403, detail="not allowed")
        if t.scope != auth.ADMIN_SCOPE:
            _check_scope(t.scope, request)
        app_ids = None if t.app_ids == "" else frozenset(json.loads(t.app_ids))
        return auth.TokenLogin(t.name, t.scope, app_ids, t.expires_at)

    def is_member(login: str) -> bool:
        with db.session() as s:
            return s.query(AllowedUser).filter_by(login=login.lower()).first() is not None

    def access_allowed(login: str) -> bool:
        return is_admin(login) or is_member(login)

    def current_login(request: Request) -> str:
        # A bearer token wins over the dev-login bypass and the cookie, so a
        # bad token is always a 401, never someone else's session.
        token = auth.bearer_token(request.headers.get("authorization"))
        if token is not None:
            return _token_login(token, request)
        if settings.dev_login:
            return settings.dev_login
        token = request.cookies.get(auth.SESSION_COOKIE)
        login = auth.read_session(token, settings.session_secret) if token else None
        if not login:
            raise HTTPException(status_code=401, detail="not authenticated")
        if not access_allowed(login):
            raise HTTPException(status_code=403, detail="not allowed")
        return login

    def current_admin(login: str = Depends(current_login)) -> str:
        if not is_admin(login):
            raise HTTPException(status_code=403, detail="admin only")
        return login

    def current_human_admin(login: str = Depends(current_admin)) -> str:
        """An admin signed in as a person. Tokens cannot mint or revoke tokens
        or change who may sign in, so nothing a leaked token grants outlives
        its revocation."""
        if login.startswith(auth.TOKEN_IDENTITY_PREFIX):
            raise HTTPException(status_code=403, detail="sign in to do that")
        return login

    Auth = Depends(current_login)
    AdminAuth = Depends(current_admin)
    HumanAdminAuth = Depends(current_human_admin)

    def is_owner(obj: App, login: str) -> bool:
        # GitHub logins ignore case, and an owner who has not signed in yet is
        # stored the way the admin typed it.
        return (obj.owner_login or "").lower() == login.lower()

    def can_see(obj: App, login: str) -> bool:
        """Owner, admin, or a member (teammate) of the app. A scoped token sees
        the apps on its list and nothing else."""
        if _is_scoped_token(login):
            return login.app_ids is None or obj.id in login.app_ids
        return (is_owner(obj, login) or is_admin(login)
                or any(m.login == login.lower() for m in obj.members))

    def visible_apps(s, login: str):
        q = s.query(App)
        if is_admin(login):
            return q
        if _is_scoped_token(login):
            return q if login.app_ids is None else q.filter(App.id.in_(login.app_ids))
        member_of = s.query(AppMember.app_id).filter(AppMember.login == login.lower())
        return q.filter(or_(func.lower(App.owner_login) == login.lower(),
                            App.id.in_(member_of)))

    def get_app_or_404(app_id: int, s, login: str, manage: bool = False) -> App:
        obj = s.get(App, app_id)
        # 404 (not 403) when not visible, to avoid leaking app existence.
        if obj is None or not can_see(obj, login):
            raise HTTPException(status_code=404, detail="app not found")
        # Members operate the app; deleting it or changing who is on it stays
        # with the owner (and admins).
        if manage and not is_owner(obj, login) and not is_admin(login):
            raise HTTPException(status_code=403, detail="only the app owner can do that")
        return obj

    def owned_deploy_or_404(deploy_id: int, s, login: str) -> Deploy:
        d = s.get(Deploy, deploy_id)
        if d is None:
            raise HTTPException(status_code=404, detail="deploy not found")
        app = s.get(App, d.app_id)
        if app is None or not can_see(app, login):
            raise HTTPException(status_code=404, detail="deploy not found")
        return d

    def redactor_for(s, obj: App, login: str) -> Callable[[str], str]:
        """Hides known values in this app's text. People and admin tokens can read
        the app's plain env values anyway, and hiding "production" everywhere
        would make their logs hard to read, so for them those stay."""
        scoped = _is_scoped_token(login)
        return redact.for_app(s, obj, crypto, settings, env=scoped, names=not scoped,
                              url_logins=scoped)

    def log_for(login: str, text: str, redacted: Callable[[str], str]) -> str:
        """A log as this caller may read it. Known values go before any cut: half
        a secret would no longer match. A scoped token gets the newest part only."""
        text = redacted(text)
        return cut_log(text) if _is_scoped_token(login) else text

    _collect_rl = RateLimiter(limit=600, window=60)   # per IP/min for /_k/e
    _webhook_rl = RateLimiter(limit=60, window=60)     # per IP/min for the webhook
    _waitlist_rl = RateLimiter(limit=10, window=60)    # per IP/min for /api/waitlist

    def _client_ip(request: Request) -> str:
        # cf-connecting-ip, then x-real-ip, then the socket peer. NEVER
        # x-forwarded-for: Traefik has no forwardedHeaders.trustedIPs, so it
        # OVERWRITES that header with its own peer (the cloudflared container)
        # and every visitor on earth arrives with the same value — verified
        # 2026-09-10, a request from a real public IP was seen as 10.0.6.3.
        # Keying a rate limit on it puts the whole internet in one bucket; the
        # same bug caused a site-wide 429 outage on ansaar.in. See
        # homelab-gitops docs/infrastructure/client-ip-and-forwarded-headers.md.
        for header in ("cf-connecting-ip", "x-real-ip"):
            value = request.headers.get(header, "").strip()
            if value:
                return value
        return (request.client.host if request.client else "").strip() or "?"

    def get_or_create_analytics(s, app_id: int) -> AppAnalytics:
        a = s.get(AppAnalytics, app_id)
        if a is None:
            a = AppAnalytics(app_id=app_id, token=analytics.new_token(), enabled=True)
            s.add(a)
            s.commit()
        return a

    # ----- health / auth routes ------------------------------------------
    # The database and docker must have worked once since the start. That stops a
    # rollout to a version that cannot use them. They are not asked again: swarm
    # kills a task that fails its health check, with the deploys it is running, and
    # that helps neither a slow docker nor a busy database.
    ready = threading.Event()

    def _wait_until_ready() -> None:
        while not ready.is_set():
            try:
                with db.session() as s:
                    s.query(App.id).first()
                docker.ping()
                ready.set()
            except Exception as e:  # noqa: BLE001
                print(f"[koyra] not ready yet: {type(e).__name__}: {e}", flush=True)
                if not run_async:
                    return
                time.sleep(2)

    if run_async:
        threading.Thread(target=_wait_until_ready, daemon=True).start()
    else:
        _wait_until_ready()

    @app.get("/api/health")
    def health():
        if not ready.is_set():
            raise HTTPException(status_code=503, detail=(
                "not ready: the database or docker has not worked yet. See the log"))
        return {"status": "ok"}

    @app.exception_handler(DockerUnavailable)
    def docker_unavailable(request: Request, exc: DockerUnavailable):
        print(f"[koyra] {request.url.path}: {exc}", flush=True)
        return JSONResponse({"detail": "docker did not answer, so the state is unknown"}, 503)

    # Prometheus scrape target (unauthenticated; reached in-cluster over the
    # `monitoring` overlay). Exposes only platform-unique signal — per-app
    # uptime, app/deploy counts, Redis reachability.
    def _redis_ping() -> bool:
        try:
            import redis
            return bool(redis.Redis(
                host=settings.redis_host, port=settings.redis_port,
                username="default", password=settings.redis_admin_password,
                socket_timeout=3, decode_responses=True).ping())
        except Exception:
            return False

    def _redis_users_missing() -> int | None:
        try:
            return len(redisbus.missing_users(db, deployer._get_redis_admin()))
        except Exception:  # noqa: BLE001 — koyracloud_redis_up reports an unreachable Redis
            return None

    @app.get("/metrics")
    def metrics_endpoint():
        ping = _redis_ping if settings.redis_admin_password else None
        return Response(kmetrics.render(
                            db, redis_ping=ping,
                            redis_users_missing=_redis_users_missing if ping else None,
                            backups=getattr(app.state, "backups", None),
                            alerts_failed=deployer.alerts.failed),
                        media_type="text/plain; version=0.0.4")

    @app.get("/api/config")
    def public_config():
        # Non-sensitive instance config for the UI (e.g. the DNS hint).
        return {"apps_domain": settings.apps_domain, "public_ip": settings.public_ip}

    @app.get("/_k/a.js")
    def analytics_beacon():
        return Response(analytics.BEACON_JS, media_type="application/javascript",
                        headers={"Cache-Control": "public, max-age=86400"})

    @app.post("/_k/e")
    async def analytics_collect(request: Request):
        cors = {"Access-Control-Allow-Origin": "*"}
        ip = _client_ip(request)
        cl = request.headers.get("content-length")
        if (cl and cl.isdigit() and int(cl) > 4096) or not _collect_rl.allow(ip):
            return Response(status_code=204, headers=cors)  # drop oversized/abusive silently
        try:
            payload = json.loads(await request.body())
        except ValueError:
            return Response(status_code=204, headers=cors)
        site = (payload.get("site") or "")[:32]
        with db.session() as s:
            rec = s.query(AppAnalytics).filter_by(token=site, enabled=True).first()
            if rec:
                ua = request.headers.get("user-agent", "")
                s.add(Hit(
                    app_id=rec.app_id,
                    path=(payload.get("path") or "/")[:512],
                    referrer=(payload.get("ref") or "")[:512],
                    visitor=analytics.visitor_hash(settings.session_secret, site, ip, ua),
                ))
                s.commit()
        return Response(status_code=204, headers=cors)

    def _stamp_apps(full_name: str, *, rejected: bool) -> None:
        """Mark every app on this repo as having had a delivery accepted or
        rejected. A good delivery clears the rejected mark, so fixing the
        secret turns the UI green on GitHub's next call."""
        now = dt.datetime.now(dt.timezone.utc)
        with db.session() as s:
            for a in s.query(App).all():
                if webhooks.repo_slug(a.repo_url) != full_name:
                    continue
                if rejected:
                    a.webhook_rejected_at = now
                else:
                    a.webhook_seen_at = now
                    a.webhook_rejected_at = None
            s.commit()

    @app.post("/api/webhooks/github")
    async def github_webhook(request: Request):
        # Unauthenticated but HMAC-verified: GitHub push → auto-deploy matching apps.
        if not _webhook_rl.allow(_client_ip(request)):
            raise HTTPException(status_code=429, detail="rate limited")
        cl = request.headers.get("content-length")
        if cl and cl.isdigit() and int(cl) > 1_000_000:
            raise HTTPException(status_code=413, detail="payload too large")
        body = await request.body()
        if not webhooks.verify_signature(settings.webhook_secret, body,
                                         request.headers.get("X-Hub-Signature-256")):
            # A hook wired up with the WRONG secret is otherwise indistinguishable
            # from no hook at all: both leave webhook_seen_at null, so the UI told
            # people "GitHub was never told" while GitHub was in fact calling on
            # every push and we were rejecting it. Record the rejection (repo read
            # from the UNVERIFIED body — a timestamp is all we take from it, and
            # the worst an unsigned caller can do is show an app this warning).
            full_name = webhooks.payload_repo(body)
            if full_name:
                logging.warning("webhook rejected (bad signature) for %s", full_name)
                _stamp_apps(full_name, rejected=True)
            raise HTTPException(status_code=401, detail="invalid signature")
        event = request.headers.get("X-GitHub-Event", "")
        try:
            payload = json.loads(body)
        except ValueError:
            raise HTTPException(status_code=400, detail="invalid payload")
        # Any verified event — including the ping GitHub fires when the hook is
        # first saved — proves the repo's webhook is wired to us. Stamp every
        # app on that repo so the UI can distinguish "webhook connected" from
        # "auto-deploy on but GitHub was never told" (which silently never fires).
        full_name = ((payload.get("repository") or {}).get("full_name") or "").lower()
        if full_name:
            _stamp_apps(full_name, rejected=False)
        if event == "ping":
            return {"ok": True}
        # push → deploy now (no-CI repos); workflow_run(success) → deploy after
        # CI passes. The repo's webhook sends whichever event suits it.
        target = webhooks.deploy_target(event, payload)
        if target is None:
            return {"ignored": event}
        full, branch, sha = target
        triggered = []
        with db.session() as s:
            for a in s.query(App).filter_by(auto_deploy=True).all():
                if webhooks.repo_slug(a.repo_url) != full or a.branch != branch:
                    continue
                # Dedup: skip a commit already deployed/in-flight (e.g. if a repo
                # ends up sending both push and workflow_run for the same sha).
                latest = (s.query(Deploy).filter_by(app_id=a.id)
                          .order_by(Deploy.id.desc()).first())
                if (latest and sha and latest.commit == sha and latest.status != "failed"
                        and (latest.status not in ACTIVE_STATUSES
                             or is_in_flight(latest, settings.build_timeout))):
                    continue
                d = Deploy(app_id=a.id, ref=a.branch, status="pending")
                s.add(d)
                s.commit()
                triggered.append((d.id, a.name))
        for did, _ in triggered:
            schedule(did)
        return {"triggered": [n for _, n in triggered]}

    @app.get("/api/auth/login")
    def login():
        if not settings.github_client_id:
            raise HTTPException(status_code=500, detail="GitHub OAuth not configured")
        state = _secrets.token_urlsafe(16)
        url = auth.authorize_url(settings.github_client_id,
                                 f"{settings.base_url}/api/auth/callback", state,
                                 scope="" if settings.github_app_slug else "read:user")
        resp = RedirectResponse(url)
        resp.set_cookie(auth.OAUTH_STATE_COOKIE, state, httponly=True,
                        samesite="lax", max_age=600)
        return resp

    @app.get("/api/auth/callback")
    def callback(request: Request, code: str, state: str = ""):
        # CSRF: the state echoed back must match the one we set at /login.
        cookie_state = request.cookies.get(auth.OAUTH_STATE_COOKIE)
        if not cookie_state or not state or not _secrets.compare_digest(state, cookie_state):
            raise HTTPException(status_code=400, detail="invalid oauth state")
        login, tok = auth.exchange_code(code, settings.github_client_id,
                                        settings.github_client_secret)
        if not access_allowed(login):
            # An admin who wants to invite this person needs the login (#114).
            logging.warning("sign-in refused: %s is not on the allowlist", login)
            raise HTTPException(status_code=403, detail=f"{login} is not allowed")
        with db.session() as s:
            u = github.find_user(s, login)
            if u is None:
                u = User(github_login=login)
                s.add(u)
            if settings.github_app_slug:
                # A GitHub App token: keep it (encrypted) to list + clone the
                # repos this user installed the App on.
                github.store_token(u, tok, crypto)
            s.flush()   # one person, one row: this one has the newest token
            s.query(User).filter(func.lower(User.github_login) == login.lower(),
                                 User.id != u.id).delete()
            s.commit()
        resp = RedirectResponse("/")
        resp.set_cookie(auth.SESSION_COOKIE,
                        auth.make_session(login, settings.session_secret),
                        httponly=True, samesite="lax", max_age=auth.SESSION_MAX_AGE)
        resp.delete_cookie(auth.OAUTH_STATE_COOKIE)
        return resp

    @app.post("/api/auth/logout")
    def logout():
        resp = Response(status_code=204)
        resp.delete_cookie(auth.SESSION_COOKIE)
        return resp

    @app.get("/api/me")
    def me(login: str = Auth):
        out = {"login": login, "is_admin": is_admin(login)}
        if isinstance(login, auth.TokenLogin):
            out |= {"scope": login.scope, "expires_at": utc_iso(login.expires_at)}
        return out

    @app.get("/api/github/repos")
    def github_repos(login: str = Auth):
        """Repos the signed-in user can deploy through the GitHub App (the New
        app picker). Inert unless GITHUB_APP_SLUG is set."""
        if not settings.github_app_slug:
            return {"enabled": False, "connected": False, "install_url": "", "repos": []}
        out = {"enabled": True, "install_url": github.install_url(settings), "repos": []}
        token = github.user_token(db, crypto, settings, login)
        if not token:  # signed in before the App was configured, or revoked
            return {**out, "connected": False}
        try:
            repos = github.list_repos(token)
        except httpx.HTTPError as exc:
            raise HTTPException(status_code=503, detail=f"GitHub API error: {exc}") from exc
        return {**out, "connected": True, "repos": repos}

    @app.post("/api/test-email")
    def test_email(body: dict, login: str = AdminAuth):
        to = (body.get("to") or "").strip()
        if not to:
            raise HTTPException(status_code=400, detail="to is required")
        if not settings.resend_api_key:
            return {"sent": False, "reason": "RESEND_API_KEY not configured"}
        ok = notifier.send_email(
            settings, to, "koyracloud test email",
            notifier._wrap("Test email", "If you got this, email alerts work. 🎉"),
            stats=deployer.alerts)
        return {"sent": ok, "from": settings.email_from}

    # ----- team / access (admin-managed invite list) ----------------------
    @app.get("/api/allowed-users")
    def list_allowed_users(login: str = AdminAuth):
        with db.session() as s:
            members = [{"login": u.login, "added_by": u.added_by}
                       for u in s.query(AllowedUser).order_by(AllowedUser.login).all()]
        return {"admins": sorted(settings.allowed_logins), "members": members}

    @app.post("/api/allowed-users", status_code=201)
    def add_allowed_user(body: AllowedUserIn, login: str = HumanAdminAuth):
        target = body.login.lower()
        if auth.is_allowed(target, settings.allowed_logins):
            raise HTTPException(status_code=409, detail="already an admin")
        with db.session() as s:
            if s.query(AllowedUser).filter_by(login=target).first():
                raise HTTPException(status_code=409, detail="already invited")
            s.add(AllowedUser(login=target, added_by=login))
            s.commit()
        return {"login": target, "added_by": login}

    @app.delete("/api/allowed-users/{member}", status_code=204)
    def remove_allowed_user(member: str, login: str = HumanAdminAuth):
        with db.session() as s:
            u = s.query(AllowedUser).filter_by(login=member.lower()).first()
            if u is None:
                raise HTTPException(status_code=404, detail="no member with that login")
            s.delete(u)
            s.commit()
        return Response(status_code=204)

    # ----- service tokens (admin-managed; the token is shown once) ---------
    def _expiry(days: int | None) -> dt.datetime | None:
        return dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=days) if days else None

    def _token_out(t: ApiToken) -> dict:
        return {"id": t.id, "name": t.name, "created_by": t.created_by,
                "created_at": utc_iso(t.created_at), "last_used_at": utc_iso(t.last_used_at),
                "revoked_at": utc_iso(t.revoked_at), "scope": t.scope,
                "expires_at": utc_iso(t.expires_at),
                "app_ids": json.loads(t.app_ids) if t.app_ids else None}   # None = every app

    @app.get("/api/tokens")
    def list_tokens(login: str = HumanAdminAuth):
        with db.session() as s:
            return [_token_out(t) for t in s.query(ApiToken).order_by(ApiToken.id).all()]

    @app.get("/api/tokens/events")
    def list_token_events(login: str = HumanAdminAuth):
        """Refused calls and writes made with tokens, newest first."""
        with db.session() as s:
            refused = s.query(ApiTokenEvent).filter(ApiTokenEvent.reason != "")
            newest = refused.order_by(ApiTokenEvent.id.desc()).first()
            # The newest of each token and kind, so a noisy token hides nothing.
            nth = func.row_number().over(
                partition_by=(ApiTokenEvent.token_name, ApiTokenEvent.reason != ""),
                order_by=ApiTokenEvent.id.desc())
            ranked = s.query(ApiTokenEvent.id, nth.label("nth")).subquery()
            rows = (s.query(ApiTokenEvent).join(ranked, ranked.c.id == ApiTokenEvent.id)
                    .filter(ranked.c.nth <= TOKEN_EVENTS_SHOWN)
                    .order_by(ApiTokenEvent.id.desc()).all())
            return {"refused": refused.count(),
                    "last_refused_at": utc_iso(newest.at) if newest else None,
                    "events": [{"id": e.id, "at": utc_iso(e.at), "token": e.token_name,
                                "method": e.method, "route": e.route, "status": e.status,
                                "client_ip": e.client_ip, "reason": e.reason} for e in rows]}

    @app.post("/api/tokens", status_code=201)
    def create_token(body: ApiTokenIn, login: str = HumanAdminAuth):
        token = auth.new_api_token()
        with db.session() as s:
            # Unique for good, revoked rows included: the name is the identity
            # that owns the apps the token creates.
            if s.query(ApiToken).filter_by(name=body.name).first():
                raise HTTPException(status_code=409, detail="token name already used")
            app_ids = sorted(set(body.app_ids or []))
            # Only apps that exist: an unknown id would be a grant on whichever
            # app is created with it later.
            if s.query(App).filter(App.id.in_(app_ids)).count() != len(app_ids):
                raise HTTPException(status_code=400, detail="unknown app in app_ids")
            t = ApiToken(name=body.name, scope=body.scope, created_by=login,
                         token_sha256=auth.hash_api_token(token, body.scope),
                         expires_at=_expiry(body.expires_in_days),
                         app_ids=json.dumps(app_ids) if app_ids else "")
            s.add(t)
            s.commit()
            out = _token_out(t)
        logging.warning("api token %s (%s) created by %s", body.name, body.scope, login)
        return {**out, "token": token}

    @app.patch("/api/tokens/{token_id}")
    def set_token_expiry(token_id: int, body: ApiTokenExpiryIn, login: str = HumanAdminAuth):
        """Also makes an expired token work again. A revoked one stays revoked."""
        with db.session() as s:
            t = s.get(ApiToken, token_id)
            if t is None:
                raise HTTPException(status_code=404, detail="token not found")
            if t.revoked_at is not None:
                raise HTTPException(status_code=409, detail="this token is revoked")
            t.expires_at = _expiry(body.expires_in_days)
            s.commit()
            out = _token_out(t)
        logging.warning("api token %s expiry set to %s by %s", out["name"],
                        out["expires_at"] or "never", login)
        return out

    @app.delete("/api/tokens/{token_id}", status_code=204)
    def revoke_token(token_id: int, login: str = HumanAdminAuth):
        with db.session() as s:
            t = s.get(ApiToken, token_id)
            if t is None:
                raise HTTPException(status_code=404, detail="token not found")
            if t.revoked_at is None:
                t.revoked_at = dt.datetime.now(dt.timezone.utc)
                s.commit()
                logging.warning("api token %s revoked by %s", t.name, login)
        return Response(status_code=204)

    # ----- managed-koyracloud waitlist (public demand validation) ---------
    @app.post("/api/waitlist", status_code=201)
    def join_waitlist(body: WaitlistIn, request: Request):
        # Public + unauthenticated. Rate-limited per IP; duplicate email is a
        # quiet success (idempotent), so re-submits don't error or double-notify.
        if not _waitlist_rl.allow(_client_ip(request)):
            raise HTTPException(status_code=429, detail="rate limited")
        with db.session() as s:
            existing = s.query(Waitlist).filter_by(email=body.email).first()
            is_new = existing is None
            if is_new:
                s.add(Waitlist(email=body.email, site_count=body.site_count))
            else:
                # Re-submit: no new row, but keep the latest ICP bucket so an
                # upgrade (e.g. 1-2 → 10+) isn't silently dropped. created_at
                # stays at first signup.
                existing.site_count = body.site_count
            s.commit()
        if is_new and settings.default_notify_email:
            threading.Thread(
                target=notifier.send_email,
                args=(settings, settings.default_notify_email,
                      "New koyracloud waitlist signup",
                      notifier._wrap("New waitlist signup",
                                     f"{html.escape(body.email)} · {body.site_count} sites")),
                kwargs={"stats": deployer.alerts, "retry_after": notifier.RETRY_AFTER},
                daemon=True).start()
        return {"ok": True}

    @app.get("/api/waitlist")
    def list_waitlist(login: str = AdminAuth):
        with db.session() as s:
            rows = s.query(Waitlist).order_by(Waitlist.id.desc()).all()
        return {"count": len(rows),
                "signups": [{"email": w.email, "site_count": w.site_count,
                             "created_at": utc_iso(w.created_at)} for w in rows]}

    # ----- apps -----------------------------------------------------------
    def _app_out(obj: App, login: str) -> AppOut:
        out = AppOut.model_validate(obj)
        # People and admin tokens get the stored URL: the Settings form sends it
        # back on save, so a stripped one would overwrite the stored login.
        if _is_scoped_token(login):
            out.repo_url = strip_url_login(obj.repo_url)
        out.latest_status = obj.deploys[0].status if obj.deploys else None
        out.last_deployed_at = obj.deploys[0].created_at if obj.deploys else None
        primary = next((d for d in obj.domains if d.is_primary), None) \
            or (obj.domains[0] if obj.domains else None)
        out.primary_host = primary.host if primary else None
        out.pinned = obj.pin is not None
        out.pinned_node = (obj.pin.node or None) if obj.pin else None
        if local := object_session(obj).get(AppLocalData, obj.id):
            out.local_node, out.local_dirs = local.node, json.loads(local.dirs)
        return out

    from urllib.parse import urlparse
    _control_host = urlparse(settings.base_url).netloc.lower().split(":")[0]

    def _is_reserved_host(host: str, own_auto: str, admin: bool = False) -> bool:
        """Block claiming the control-plane host, the apps-domain apex, or any
        in-zone subdomain other than this app's own auto-subdomain (``own_auto``).
        The whole apps_domain is the platform's namespace, so a custom domain a
        user attaches must be external. An extra zone and every host under it
        are the platform's too: only an admin may attach one."""
        host = host.lower()
        apps = settings.apps_domain.lower()
        reserved = {apps, _control_host, *(h.lower() for h in settings.reserved_hosts)}
        if host in reserved:
            return True
        if host.endswith("." + apps):
            return host != own_auto.lower()
        if host in settings.extra_zones or _extra_zone_of(host):
            return not admin
        return False

    def _new_subdomain_token(s) -> str:
        """A short random slug that no existing app already uses (so default
        URLs are collision-free)."""
        while True:
            token = _secrets.token_hex(3)
            if not s.query(App).filter_by(subdomain_token=token).first():
                return token

    def _resolve(host: str) -> set[str]:
        try:
            return set(socket.gethostbyname_ex(host)[2])
        except OSError:
            return set()

    def _dns_ok(host: str) -> bool | None:
        """True if host resolves to the homelab IP, False if it resolves
        elsewhere, None if unknown (no configured IP or resolution failed).
        A host under an extra zone is proxied like the zone's wildcard, so it
        must resolve to the same edge IPs as the wildcard does (None when the
        wildcard itself does not resolve)."""
        zone = _extra_zone_of(host)
        if zone:
            wildcard = _resolve(f"{_WILDCARD_PROBE}.{zone}")
            if not wildcard:
                return None
            return bool(_resolve(host) & wildcard)
        if not settings.public_ip:
            return None
        try:
            return socket.gethostbyname(host) == settings.public_ip
        except OSError:
            return False

    def _in_apps_zone(host: str) -> bool:
        """The app's own auto-subdomain (under the configured apps_domain) is
        already in the SaaS zone — no Cloudflare custom hostname is needed."""
        apps = settings.apps_domain.lower()
        h = host.lower()
        return h == apps or h.endswith("." + apps)

    def _extra_zone_of(host: str) -> str | None:
        """The KOYRA_EXTRA_ZONES zone a host sits under, if any. The zone apex
        is not under it: a ``*.<zone>`` wildcard does not cover the apex."""
        h = host.lower()
        return next((z for z in settings.extra_zones if h.endswith("." + z)), None)

    def _in_zone(host: str) -> bool:
        """In-zone hosts are routed by the zone's own proxied wildcard: no
        Cloudflare for SaaS custom hostname."""
        return _in_apps_zone(host) or _extra_zone_of(host) is not None

    def _domain_out(d: Domain) -> DomainOut:
        """Serialize a Domain, layering in DNS + Cloudflare custom-hostname
        state. For Cloudflare-managed hosts (those with a DomainCert) the status
        comes from the cert: such a host CNAMEs to the SaaS origin → Cloudflare
        anycast, so the WAN-IP ``dns_ok`` check is meaningless and is suppressed
        in favour of the edge cert status."""
        out = DomainOut.model_validate(d)
        if d.cert is not None:
            out.dns_ok = None
            out.ssl_status = d.cert.ssl_status or None
            out.verified = d.cert.ssl_status == "active"
            out.records = [DnsRecord(**r) for r in cloudflare.records_for(d.host)]
            if len(out.records) < 2:
                out.problem = ("Cloudflare did not answer, so the record for the certificate "
                               "is missing below. Reload the page")
            # Only when ownership hasn't auto-validated (rare with the proxied
            # traffic CNAME) does the customer need the extra TXT record.
            if d.cert.ownership_status != "active" and d.cert.ownership_name:
                out.records.append(DnsRecord(
                    type="TXT", name=d.cert.ownership_name, value=d.cert.ownership_value))
        elif cloudflare.configured and not _in_zone(d.host):
            # Not the server's IP address: this host must point to Cloudflare.
            out.problem = ("this domain is not registered with Cloudflare yet. Click verify to "
                           "try again. The control plane's log has the reason")
        else:
            out.dns_ok = _dns_ok(d.host)
        return out

    def _ensure_cert(s, d: Domain) -> DomainCert | None:
        """Register/adopt a Cloudflare custom hostname for a custom host that
        lacks a DomainCert, persisting the row. No-op (returns None) for the
        in-zone auto-subdomain, when Cloudflare isn't configured, or on error.
        ``create_custom_hostname`` adopts an already-existing hostname, so this
        is safe to call repeatedly and as a backfill for pre-existing domains."""
        if d.cert is not None:
            return d.cert
        if not cloudflare.configured or _in_zone(d.host):
            return None
        created = cloudflare.create_custom_hostname(d.host)
        if not created or not created.get("id"):  # guard against a malformed/empty result
            return None
        dcv = cloudflare.dcv_uuid()
        own = created.get("ownership") or {}
        d.cert = DomainCert(
            cf_hostname_id=created["id"], ssl_status=created["ssl_status"],
            ownership_status=created["status"],
            dcv_target=(f"{d.host}.{dcv}.dcv.cloudflare.com" if dcv else ""),
            ownership_name=own.get("name", ""), ownership_value=own.get("value", ""),
            last_checked=dt.datetime.now(dt.timezone.utc))
        # Commit, not flush: a flushed write holds SQLite's write lock, and the
        # caller's next Cloudflare call (or the backfill's next domain) would
        # hold it across a slow HTTP request (#127).
        s.commit()
        return d.cert

    def _backfill_certs() -> None:
        """One-shot: register/adopt CF custom hostnames for existing custom
        domains that predate the feature (no DomainCert yet)."""
        if not cloudflare.configured:
            return
        try:
            with db.session() as s:
                for d in s.query(Domain).all():
                    if d.cert is None and not _in_zone(d.host):
                        _ensure_cert(s, d)
                s.commit()
        except Exception as e:  # noqa: BLE001 — best-effort; never block startup
            print(f"[koyra:cf] backfill failed: {e}", flush=True)

    @app.get("/api/apps", response_model=list[AppOut])
    def list_apps(login: str = Auth):
        with db.session() as s:
            return [_app_out(a, login) for a in visible_apps(s, login).order_by(App.name).all()]

    @app.post("/api/apps", response_model=AppOut, status_code=201)
    def create_app_route(body: AppCreate, login: str = Auth):
        with db.session() as s:
            if s.query(App).filter_by(name=body.name).first():
                raise HTTPException(status_code=409, detail="app name already exists")
            obj = App(name=body.name, repo_url=body.repo_url, branch=body.branch,
                      auto_deploy=body.auto_deploy, owner_login=login,
                      subdomain_token=_new_subdomain_token(s))
            s.add(obj)
            s.flush()
            # Seed the default auto-subdomain (<name>-<token>.<apps_domain>) as
            # the primary domain.
            s.add(Domain(app_id=obj.id,
                         host=auto_subdomain(obj.name, obj.subdomain_token, settings),
                         is_primary=True))
            s.add(AppAnalytics(app_id=obj.id, token=analytics.new_token(), enabled=True))
            s.add(AppNotify(app_id=obj.id, owner_login=login, notify_email=""))
            s.commit()
            return _app_out(obj, login)

    @app.patch("/api/apps/{app_id}", response_model=AppOut)
    def update_app(app_id: int, body: AppUpdate, login: str = Auth):
        with db.session() as s:
            obj = get_app_or_404(app_id, s, login)
            if body.repo_url is not None and body.repo_url != obj.repo_url:
                # Repointing an app at another repo is how *different code* ends
                # up on a live service — a manual Deploy clones the new URL, and
                # the webhook starts matching the new slug. That is at least as
                # sensitive as deleting the app, so it takes the same bar:
                # owner or admin. Members keep branch/auto_deploy/pinned.
                get_app_or_404(app_id, s, login, manage=True)
                old_url = obj.repo_url
                obj.repo_url = body.repo_url
                # These two timestamps describe the OLD repo's webhook. Left
                # alone the Settings tab would say "✓ webhook connected" about a
                # repo nobody has wired up yet — the exact confusion #82 fixed.
                # Cleared, so the UI asks for the new repo's hook until GitHub
                # calls for it.
                obj.webhook_seen_at = None
                obj.webhook_rejected_at = None
                # The app's BuiltImage rows are deliberately KEPT. A commit sha
                # pins its tree exactly, so an image built from that commit and
                # those build-args is the same code whichever URL it came from
                # (a fork sharing a sha shares the content). Dropping them would
                # also break cron: scheduler.launch resolves the live deploy's
                # image from these rows, so every run between here and the next
                # deploy would ask for a tag that was never pushed.
                # Audit: rare, sensitive, and invisible afterwards (the old URL
                # is gone). WARNING level so it survives the default log config.
                logging.warning("app %s (%s): repo_url changed by %s: %s -> %s",
                                obj.id, obj.name, login, strip_url_login(old_url),
                                strip_url_login(obj.repo_url))
            if body.branch is not None:
                obj.branch = body.branch
            if body.auto_deploy is not None:
                obj.auto_deploy = body.auto_deploy
            if body.pinned is not None:
                # Toggle the pin row. Enabling leaves node empty; the next deploy
                # reads back where swarm placed the app and records it. Disabling
                # drops the constraint from the next deploy (app free to move).
                if body.pinned and obj.pin is None:
                    obj.pin = AppPin(app_id=obj.id)
                elif not body.pinned and obj.pin is not None:
                    obj.pin = None
            s.commit()
            return _app_out(obj, login)

    @app.get("/api/apps/status")
    def apps_status(login: str = Auth):
        # One docker call for the whole list; mapped to each app by service name.
        overview = docker.services_overview()
        with db.session() as s:
            apps = visible_apps(s, login).all()
            result = {}
            for a in apps:
                svc = f"koyra-{a.name}_{a.name}"
                st = overview.get(svc)
                result[str(a.id)] = ({"exists": True, **st} if st
                                     else {"exists": False, "running": 0, "desired": 0})
        return result

    @app.get("/api/apps/{app_id}", response_model=AppOut)
    def get_app(app_id: int, login: str = Auth):
        with db.session() as s:
            return _app_out(get_app_or_404(app_id, s, login), login)

    @app.delete("/api/apps/{app_id}", status_code=204)
    def delete_app(app_id: int, login: str = Auth):
        with db.session() as s:
            obj = get_app_or_404(app_id, s, login, manage=True)
            name = obj.name
        # Under the deploy lock, so no deploy can start the app again meanwhile. One
        # that waits for the lock finds its row gone and stops.
        with deployer.exclusive(app_id) as free:
            if not free:
                raise HTTPException(status_code=409, detail=(
                    "a deploy of this app is running. Wait for it to end, then delete the app"))
            _delete_app(app_id, name, login)
        return Response(status_code=204)

    def _delete_app(app_id: int, name: str, login: str) -> None:
        # Stop the app before its row goes. Without the row nobody can see that it
        # still runs, or try again (#98). A stack that does not exist is no error.
        try:
            for _ in docker.remove(f"koyra-{name}"):
                pass
        except Exception as e:  # noqa: BLE001
            print(f"[koyra] could not remove stack koyra-{name}: {e}", flush=True)
            raise HTTPException(status_code=503, detail=(
                "the app was not deleted: docker could not remove its services, so it may "
                "still be running. Try again")) from e
        with db.session() as s:
            obj = get_app_or_404(app_id, s, login, manage=True)
            # Background state isn't an App relationship — clean it explicitly so
            # no cron jobs/runs or Redis credential are orphaned.
            for j in s.query(CronJob).filter_by(app_id=app_id).all():
                s.delete(j)   # cascades its CronRun history
            s.query(AppLocalData).filter_by(app_id=app_id).delete()
            ar = s.get(AppRedis, app_id)
            redis_user = ar.username if ar else ""
            if ar:
                s.delete(ar)
            # SQLite can give a deleted app's id to the next new app, and a token
            # must not inherit that one.
            for t in s.query(ApiToken).filter(ApiToken.app_ids != "").all():
                t.app_ids = json.dumps([i for i in json.loads(t.app_ids) if i != app_id])
            s.delete(obj)
            s.commit()
        if redis_user:  # drop the scoped ACL user from the shared instance
            try:
                redisbus.drop_user(deployer._get_redis_admin(), redis_user)
            except Exception as e:  # noqa: BLE001 - its password is gone, so nobody can use it
                print(f"[koyra:redis] could not remove user {redis_user}: {e}", flush=True)

    # ----- env vars -------------------------------------------------------
    @app.get("/api/apps/{app_id}/env", response_model=list[EnvVarIn])
    def get_env(app_id: int, login: str = Auth):
        with db.session() as s:
            obj = get_app_or_404(app_id, s, login)
            return [EnvVarIn(key=e.key, value=e.value) for e in obj.env_vars]

    @app.put("/api/apps/{app_id}/env", response_model=list[EnvVarIn])
    def put_env(app_id: int, body: list[EnvVarIn], login: str = Auth):
        with db.session() as s:
            obj = get_app_or_404(app_id, s, login)
            obj.env_vars.clear()
            s.flush()
            for item in body:
                item.key = item.key.strip()   # a pasted "NAME " never reached the build
            keys = [item.key for item in body]
            if "" in keys or len(set(keys)) < len(keys):
                raise HTTPException(status_code=422, detail="each variable needs its own name")
            for item in body:
                s.add(EnvVar(app_id=obj.id, key=item.key, value=item.value))
            s.commit()
            # Not obj.env_vars: that is still the list cleared above.
            return body

    # ----- secrets (values never returned) --------------------------------
    @app.get("/api/apps/{app_id}/secrets", response_model=list[str])
    def list_secret_keys(app_id: int, login: str = Auth):
        with db.session() as s:
            obj = get_app_or_404(app_id, s, login)
            return [sec.key for sec in obj.secrets]

    @app.put("/api/apps/{app_id}/secrets", status_code=204)
    def put_secret(app_id: int, body: SecretIn, login: str = Auth):
        with db.session() as s:
            obj = get_app_or_404(app_id, s, login)
            body.key = body.key.strip()
            if not body.key:
                raise HTTPException(status_code=422, detail="the secret needs a name")
            # Names were not always trimmed: replace an old "NAME " too.
            existing = next((x for x in sorted(obj.secrets, key=lambda x: x.key != body.key)
                             if x.key.strip() == body.key), None)
            token = crypto.encrypt(body.value)
            if existing:
                existing.key, existing.value_encrypted = body.key, token
            else:
                s.add(Secret(app_id=obj.id, key=body.key, value_encrypted=token))
            s.commit()
        return Response(status_code=204)

    @app.delete("/api/apps/{app_id}/secrets/{key}", status_code=204)
    def delete_secret(app_id: int, key: str, login: str = Auth):
        with db.session() as s:
            obj = get_app_or_404(app_id, s, login)
            sec = next((x for x in obj.secrets if x.key == key), None)
            if sec is None:
                raise HTTPException(status_code=404, detail="no secret with that name")
            s.delete(sec)
            s.commit()
        return Response(status_code=204)

    # ----- domains --------------------------------------------------------
    @app.get("/api/apps/{app_id}/domains", response_model=list[DomainOut])
    def list_domains(app_id: int, login: str = Auth):
        with db.session() as s:
            obj = get_app_or_404(app_id, s, login)
            return [_domain_out(d) for d in obj.domains]

    @app.post("/api/apps/{app_id}/domains", response_model=DomainOut, status_code=201)
    def add_domain(app_id: int, body: DomainIn, login: str = Auth):
        with db.session() as s:
            obj = get_app_or_404(app_id, s, login)
            own_auto = auto_subdomain(obj.name, obj.subdomain_token, settings)
            if _is_reserved_host(body.host, own_auto, admin=is_admin(login)):
                raise HTTPException(status_code=400, detail="that host is reserved")
            if s.query(Domain).filter_by(host=body.host).first():
                raise HTTPException(status_code=409, detail="domain already in use")
            # A chosen host under an extra zone becomes the app's primary
            # domain; the auto-subdomain stays routed as a fallback.
            chosen = _extra_zone_of(body.host) is not None
            if chosen:
                for other in obj.domains:
                    other.is_primary = False
            d = Domain(app_id=obj.id, host=body.host,
                       is_primary=chosen or len(obj.domains) == 0)
            # Register external custom domains with Cloudflare for SaaS so the
            # edge mints + renews their cert (adopts an existing hostname if one
            # is already there). The app's own in-zone auto-subdomain needs none.
            # CF failures are non-fatal: the domain is still saved; records
            # simply won't appear until a later verify/backfill succeeds.
            # Called before `d` joins the session, so no write lock is held
            # during the Cloudflare request (#127).
            _ensure_cert(s, d)
            s.add(d)
            s.flush()
            deploy_id = _redeploy_if_live(s, obj)
            s.commit()
            out = _domain_out(d)
        if deploy_id is not None:
            schedule(deploy_id)
        return out

    @app.post("/api/apps/{app_id}/domains/{domain_id}/primary", response_model=DomainOut)
    def set_primary_domain(app_id: int, domain_id: int, login: str = Auth):
        with db.session() as s:
            obj = get_app_or_404(app_id, s, login)
            target = next((d for d in obj.domains if d.id == domain_id), None)
            if target is None:
                raise HTTPException(status_code=404, detail="domain not found")
            for d in obj.domains:
                d.is_primary = d.id == domain_id
            s.commit()
            return _domain_out(target)

    @app.delete("/api/apps/{app_id}/domains/{domain_id}", status_code=204)
    def delete_domain(app_id: int, domain_id: int, login: str = Auth):
        cf_hostname_id = ""
        with db.session() as s:
            obj = get_app_or_404(app_id, s, login)
            target = next((d for d in obj.domains if d.id == domain_id), None)
            if target is None:
                raise HTTPException(status_code=404, detail="domain not found")
            if target.cert is not None:
                cf_hostname_id = target.cert.cf_hostname_id
            was_primary = target.is_primary
            s.delete(target)
            s.flush()
            remaining = s.query(Domain).filter_by(app_id=obj.id).order_by(Domain.id).all()
            if was_primary and remaining:
                remaining[0].is_primary = True
            deploy_id = _redeploy_if_live(s, obj)
            s.commit()
        # Best-effort: drop the Cloudflare custom hostname (non-fatal).
        if cf_hostname_id:
            cloudflare.delete_custom_hostname(cf_hostname_id)
        if deploy_id is not None:
            schedule(deploy_id)
        return Response(status_code=204)

    @app.post("/api/apps/{app_id}/domains/{domain_id}/verify", response_model=DomainOut)
    def verify_domain(app_id: int, domain_id: int, login: str = Auth):
        """Poll Cloudflare for the custom hostname's live status and persist it."""
        with db.session() as s:
            obj = get_app_or_404(app_id, s, login)
            target = next((d for d in obj.domains if d.id == domain_id), None)
            if target is None:
                raise HTTPException(status_code=404, detail="domain not found")
            # Backfill: a custom host with no cert yet (added before the feature,
            # or while CF was unconfigured) gets registered/adopted here.
            cert = _ensure_cert(s, target)
            if cert is None and cloudflare.configured and not _in_zone(target.host):
                raise HTTPException(status_code=503, detail=(
                    "Cloudflare did not register this domain. The control plane's log has the reason"))
            if cert is not None and cert.cf_hostname_id:
                info = cloudflare.get_custom_hostname(cert.cf_hostname_id)
                if info is None and cloudflare.configured:
                    raise HTTPException(status_code=503, detail=(
                        "Cloudflare did not give the state of this domain. Try again later"))
                if info:
                    cert.ssl_status = info["ssl_status"]
                    cert.ownership_status = info["status"]
                    own = info.get("ownership") or {}
                    cert.ownership_name = own.get("name", "")
                    cert.ownership_value = own.get("value", "")
                    cert.last_checked = dt.datetime.now(dt.timezone.utc)
            s.commit()
            return _domain_out(target)

    # ----- runtime (live service) ----------------------------------------
    def _service_name(name: str) -> str:
        return f"koyra-{name}_{name}"

    @app.get("/api/apps/{app_id}/status")
    def runtime_status(app_id: int, login: str = Auth):
        with db.session() as s:
            obj = get_app_or_404(app_id, s, login)
            name, redacted = obj.name, redactor_for(s, obj, login)
        st = docker.service_status(_service_name(name))
        # A task error is free text from docker and can quote a command or a value.
        return {**st, "errors": [redacted(e) for e in st.get("errors", [])],
                "tasks": [{**t, "error": redacted(t.get("error", ""))}
                          for t in st.get("tasks", [])]}

    @app.get("/api/apps/{app_id}/runtime-logs")
    def runtime_logs(app_id: int, tail: int = 200, login: str = Auth):
        with db.session() as s:
            obj = get_app_or_404(app_id, s, login)
            name, redacted = obj.name, redactor_for(s, obj, login)
        return {"logs": log_for(login, docker.service_logs(
            _service_name(name), min(max(tail, 10), 1000)), redacted)}

    @app.get("/api/apps/{app_id}/uptime")
    def app_uptime(app_id: int, login: str = Auth):
        with db.session() as s:
            get_app_or_404(app_id, s, login)
        return monitor.uptime_summary(db, app_id)

    # ----- members: teammates who can see + operate the app ----------------
    @app.get("/api/apps/{app_id}/members")
    def list_members(app_id: int, login: str = Auth):
        with db.session() as s:
            obj = get_app_or_404(app_id, s, login)
            return {"owner_login": obj.owner_login,
                    "members": sorted(m.login for m in obj.members)}

    @app.put("/api/apps/{app_id}/members", status_code=204)
    def add_member(app_id: int, body: AllowedUserIn, login: str = Auth):
        target = body.login.lower()
        with db.session() as s:
            obj = get_app_or_404(app_id, s, login, manage=True)
            if target != (obj.owner_login or "").lower() and \
                    not any(m.login == target for m in obj.members):
                s.add(AppMember(app_id=obj.id, login=target))
                s.commit()

    @app.delete("/api/apps/{app_id}/members/{member}", status_code=204)
    def remove_member(app_id: int, member: str, login: str = Auth):
        with db.session() as s:
            obj = get_app_or_404(app_id, s, login, manage=True)
            if not s.query(AppMember).filter_by(app_id=obj.id, login=member.lower()).delete():
                raise HTTPException(status_code=404, detail="no member with that login")
            s.commit()

    @app.put("/api/apps/{app_id}/owner")
    def set_owner(app_id: int, body: AllowedUserIn, login: str = HumanAdminAuth):
        """Hand an app to someone else (#80). The previous owner keeps no access,
        unless they are an admin or are added as a member."""
        target = body.login.lower()
        if not access_allowed(target):
            raise HTTPException(status_code=422, detail=(
                f"@{target} cannot sign in here yet. Invite them on the Team page first"))
        with db.session() as s:
            obj = get_app_or_404(app_id, s, login, manage=True)
            # Their own spelling, once they have signed in.
            user = github.find_user(s, target)
            target = user.github_login if user else target
            old = obj.owner_login
            obj.owner_login = target
            if obj.notify:
                obj.notify.owner_login = target
            s.query(AppMember).filter_by(app_id=obj.id, login=target.lower()).delete()
            s.commit()
            # Audit, like a changed repo_url: rare, and the old value is gone.
            logging.warning("app %s (%s): owner changed by %s: %s -> %s",
                            obj.id, obj.name, login, old, target)
        return {"owner_login": target}

    @app.delete("/api/apps/{app_id}/local-data", status_code=204)
    def forget_local_data(app_id: int, login: str = Auth):
        """Let the app be deployed without its persist_local files (#109). The files
        stay on the node; the record that protects them goes, and the pin's node with
        it, so that the app can start elsewhere."""
        if login.startswith(auth.TOKEN_IDENTITY_PREFIX):
            raise HTTPException(status_code=403, detail="sign in to do that")
        with db.session() as s:
            get_app_or_404(app_id, s, login, manage=True)
        # Under the deploy lock: a running deploy would write the record again.
        with deployer.exclusive(app_id) as free:
            if not free:
                raise HTTPException(status_code=409, detail=(
                    "a deploy of this app is running. Wait for it to end, then try again"))
            with db.session() as s:
                obj = get_app_or_404(app_id, s, login, manage=True)
                rec = s.get(AppLocalData, app_id)
                if rec is None:
                    raise HTTPException(status_code=404, detail="this app has no data on a node")
                logging.warning("app %s (%s): local data on %s (%s) forgotten by %s",
                                obj.id, obj.name, rec.node, rec.dirs, login)
                s.delete(rec)
                if obj.pin:
                    obj.pin.node = ""
                s.commit()

    @app.get("/api/apps/{app_id}/notify")
    def get_notify(app_id: int, login: str = Auth):
        with db.session() as s:
            obj = get_app_or_404(app_id, s, login)
            n = obj.notify
            return {"owner_login": n.owner_login if n else "",
                    "notify_email": n.notify_email if n else "",
                    "email_configured": bool(settings.resend_api_key),
                    # Why this app's newest email failed; "" if it was sent.
                    "email_error": deployer.alerts.email_error(app_id)}

    @app.put("/api/apps/{app_id}/notify", status_code=204)
    def set_notify(app_id: int, body: NotifyIn, login: str = Auth):
        email = body.notify_email.strip()
        if email and not _EMAIL_RE.match(email):
            raise HTTPException(status_code=422, detail="invalid email")
        with db.session() as s:
            obj = get_app_or_404(app_id, s, login)
            n = obj.notify or AppNotify(app_id=obj.id)
            n.notify_email = email
            s.add(n)
            s.commit()
        return Response(status_code=204)

    @app.get("/api/apps/{app_id}/analytics")
    def app_analytics(app_id: int, days: int = 7, login: str = Auth):
        with db.session() as s:
            get_app_or_404(app_id, s, login)
            rec = get_or_create_analytics(s, app_id)
            token, enabled = rec.token, rec.enabled
        data = analytics.aggregate(db, app_id, days=min(max(days, 1), 30))
        snippet = (f'<script defer src="{settings.base_url}/_k/a.js" '
                   f'data-site="{token}"></script>')
        return {**data, "enabled": enabled, "snippet": snippet}

    @app.put("/api/apps/{app_id}/analytics", status_code=204)
    def set_analytics(app_id: int, body: AnalyticsIn, login: str = Auth):
        with db.session() as s:
            get_app_or_404(app_id, s, login)
            rec = get_or_create_analytics(s, app_id)
            rec.enabled = body.enabled
            s.commit()
        return Response(status_code=204)

    # ----- background: workers, cron, redis -------------------------------
    def _worker_status(app_name: str) -> list[dict]:
        """Worker services are ``koyra-<app>_<app>-<worker>``; derive the list +
        replica counts from the one services overview (no per-worker DB rows)."""
        prefix = f"koyra-{app_name}_{app_name}-"
        out = []
        for svc, st in docker.services_overview().items():
            if svc.startswith(prefix):
                out.append({"name": svc[len(prefix):],
                            "running": st.get("running", 0),
                            "desired": st.get("desired", 0)})
        return sorted(out, key=lambda w: w["name"])

    def _owned_cron_job(app_id: int, job_id: int, s, login: str) -> CronJob:
        obj = get_app_or_404(app_id, s, login)
        j = s.get(CronJob, job_id)
        if j is None or j.app_id != obj.id:
            raise HTTPException(status_code=404, detail="cron job not found")
        return j

    @app.get("/api/apps/{app_id}/background")
    def app_background(app_id: int, login: str = Auth):
        with db.session() as s:
            obj = get_app_or_404(app_id, s, login)
            name = obj.name
            redis_on = s.get(AppRedis, app_id) is not None
            redacted = redactor_for(s, obj, login) if _is_scoped_token(login) else str
            has_live = s.query(Deploy.id).filter_by(app_id=app_id, status="live").first() is not None
            cron = []
            for j in s.query(CronJob).filter_by(app_id=app_id).order_by(CronJob.name).all():
                last = (s.query(CronRun).filter_by(cron_job_id=j.id)
                        .order_by(CronRun.id.desc()).first())
                cron.append({
                    "id": j.id, "name": j.name, "schedule": j.schedule,
                    "command": redacted(j.command), "enabled": j.enabled,
                    "last_run_at": utc_iso(j.last_run_at),
                    "next_run_at": utc_iso(scheduler.next_run(j)),
                    "last_status": last.status if last else None,
                    # Due, but skipped at every tick until a deploy is live (#100).
                    "waiting_for_deploy": not has_live,
                })
        try:
            workers, unknown = _worker_status(name), False
        except DockerUnavailable:
            workers, unknown = [], True
        return {"redis": {"enabled": redis_on, "prefix": name},
                "workers": workers, "workers_unknown": unknown, "cron": cron}

    @app.get("/api/apps/{app_id}/workers/{worker}/logs")
    def worker_logs(app_id: int, worker: str, tail: int = 200, login: str = Auth):
        with db.session() as s:
            obj = get_app_or_404(app_id, s, login)
            name, redacted = obj.name, redactor_for(s, obj, login)
        svc = f"koyra-{name}_{worker_service_name(name, worker)}"
        return {"logs": log_for(login, docker.service_logs(svc, min(max(tail, 10), 1000)),
                                redacted)}

    @app.get("/api/apps/{app_id}/cron/{job_id}/runs")
    def cron_runs(app_id: int, job_id: int, limit: int = 20, login: str = Auth):
        with db.session() as s:
            _owned_cron_job(app_id, job_id, s, login)
            runs = (s.query(CronRun).filter_by(cron_job_id=job_id)
                    .order_by(CronRun.id.desc()).limit(min(max(limit, 1), 100)).all())
            return [{
                "id": r.id, "status": r.status, "exit_code": r.exit_code,
                "started_at": utc_iso(r.started_at),
                "finished_at": utc_iso(r.finished_at),
            } for r in runs]

    @app.get("/api/apps/{app_id}/cron/{job_id}/runs/{run_id}/log")
    def cron_run_log(app_id: int, job_id: int, run_id: int, login: str = Auth):
        with db.session() as s:
            _owned_cron_job(app_id, job_id, s, login)
            redacted = redactor_for(s, s.get(App, app_id), login)
            r = s.get(CronRun, run_id)
            if r is None or r.cron_job_id != job_id:
                raise HTTPException(status_code=404, detail="run not found")
            return {"status": r.status, "exit_code": r.exit_code,
                    "log": log_for(login, r.log or "", redacted)}

    @app.post("/api/apps/{app_id}/cron/{job_id}/run", status_code=202)
    def cron_run_now(app_id: int, job_id: int, login: str = Auth):
        with db.session() as s:
            _owned_cron_job(app_id, job_id, s, login)
        run_id = launch_cron(job_id)
        if run_id is None:
            raise HTTPException(status_code=409, detail="nothing to run: this app has no live deploy yet")
        return {"launched": True, "run_id": run_id}

    # ----- deploys --------------------------------------------------------
    @app.get("/api/apps/{app_id}/deploys", response_model=list[DeployOut])
    def list_deploys(app_id: int, login: str = Auth):
        with db.session() as s:
            obj = get_app_or_404(app_id, s, login)
            return [DeployOut.model_validate(d) for d in obj.deploys]

    @app.post("/api/apps/{app_id}/deploys", response_model=DeployOut, status_code=201)
    def trigger_deploy(app_id: int, body: DeployTrigger | None = None, login: str = Auth):
        with db.session() as s:
            obj = get_app_or_404(app_id, s, login)
            ref = (body.ref if body and body.ref else None) or obj.branch
            d = Deploy(app_id=obj.id, ref=ref, status="pending",
                       rebuild=bool(body and body.rebuild))
            s.add(d)
            s.commit()
            deploy_id = d.id
            out = DeployOut.model_validate(d)
        schedule(deploy_id)
        return out

    @app.get("/api/deploys/{deploy_id}", response_model=DeployOut)
    def get_deploy(deploy_id: int, login: str = Auth):
        with db.session() as s:
            return DeployOut.model_validate(owned_deploy_or_404(deploy_id, s, login))

    @app.get("/api/deploys/{deploy_id}/log")
    def get_deploy_log(deploy_id: int, login: str = Auth):
        with db.session() as s:
            d = owned_deploy_or_404(deploy_id, s, login)
            return {"status": d.status, "log": log_for(login, d.log or "",
                                                      redactor_for(s, d.app, login))}

    @app.get("/api/deploys/{deploy_id}/logs")
    def stream_deploy_logs(deploy_id: int, login: str = Auth):
        with db.session() as s:  # authorize once before streaming
            redacted = redactor_for(
                s, owned_deploy_or_404(deploy_id, s, login).app, login)

        def gen():
            sent = 0
            last = time.monotonic()
            first, ended = True, None   # ended: when this stream saw the final status
            while True:
                with db.session() as s:
                    d = s.get(Deploy, deploy_id)
                    if d is None:
                        return
                    log, status, finished = d.log or "", d.status, d.finished_at
                if len(log) > sent:
                    for line in redacted(log[sent:]).splitlines():
                        yield f"data: {line}\n\n"
                    sent = len(log)
                    last = time.monotonic()
                if status in TERMINAL and ended is None:
                    ended = float("-inf") if first else time.monotonic()
                first = False
                # The last lines (hints, the webhook's result) come after the
                # final status, so wait for the deploy to finish writing.
                if ended is not None and (finished or time.monotonic() - ended > SSE_END_GRACE):
                    yield f"event: done\ndata: {status}\n\n"
                    return
                # A quiet step (pip install, the converge wait) sends nothing,
                # and a proxy drops an idle stream. An SSE comment keeps it open.
                if time.monotonic() - last >= SSE_KEEPALIVE_SECONDS:
                    yield ": keepalive\n\n"
                    last = time.monotonic()
                time.sleep(0.5)
        return StreamingResponse(gen(), media_type="text/event-stream")

    @app.post("/api/apps/{app_id}/rollback", response_model=DeployOut, status_code=201)
    def rollback(app_id: int, body: RollbackRequest, login: str = Auth):
        with db.session() as s:
            obj = get_app_or_404(app_id, s, login)
            target = s.get(Deploy, body.deploy_id)
            if target is None or target.app_id != obj.id or not target.commit:
                raise HTTPException(status_code=400, detail="invalid rollback target")
            d = Deploy(app_id=obj.id, ref=target.commit, status="pending", image=target.image)
            s.add(d)
            s.commit()
            deploy_id = d.id
            out = DeployOut.model_validate(d)
        schedule(deploy_id)
        return out

    # ----- SPA ------------------------------------------------------------
    if WEB_DIST.is_dir():
        _web_root = WEB_DIST.resolve()
        _STATIC_EXTS = {".xml", ".txt", ".json", ".map", ".js", ".css", ".ico",
                        ".png", ".jpg", ".svg", ".webp", ".gz"}

        @app.get("/{full_path:path}")
        def spa(full_path: str):
            if full_path == "api" or full_path.startswith("api/"):
                raise HTTPException(status_code=404, detail="not found")
            # Serve a real static file only if it resolves INSIDE web/dist
            # (blocks ../ path traversal); otherwise fall back to the SPA shell.
            # Directory paths (e.g. /blog/<slug>) resolve to their prerendered
            # <dir>/index.html so crawlers get server-side HTML for those routes.
            if full_path:
                candidate = (WEB_DIST / full_path).resolve()
                if (candidate == _web_root or
                        str(candidate).startswith(str(_web_root) + os.sep)):
                    if candidate.is_file():
                        return FileResponse(candidate)
                    prerendered = candidate / "index.html"
                    if prerendered.is_file():
                        return FileResponse(prerendered)
            # A missing file-like path (sitemap-index.xml, foo.js, ...) is a
            # real 404, not the HTML shell: crawlers treat a 200 text/html at a
            # sitemap URL as an invalid sitemap. Client routes have no extension.
            if os.path.splitext(full_path)[1].lower() in _STATIC_EXTS:
                raise HTTPException(status_code=404, detail="not found")
            # "/" is the prerendered landing page, which carries the GA tag.
            # Everything else is the dashboard and gets app.html, the bare shell
            # with no GA tag (#132). A build without the prerender step has only
            # index.html.
            shell = _web_root / "app.html"
            if not full_path or not shell.is_file():
                shell = _web_root / "index.html"
            return FileResponse(shell)

    # Background uptime monitor (production only; run_async gates real bg work).
    if run_async and settings.uptime_enabled:
        def _on_transition(app_id: int, state: str) -> None:
            print(f"[koyra:uptime] app {app_id} -> {state}", flush=True)
            notify_event(app_id, "recovered" if state == "up" else "down", topic="uptime")
        monitor.UptimeMonitor(db, settings.uptime_interval,
                              on_transition=_on_transition,
                              services=docker.services_overview).start()

    if run_async and settings.redis_admin_password:
        redisbus.AclReconciler(db, crypto, deployer._get_redis_admin()).start()

    # Cron scheduler: launch due jobs as Swarm run-to-completion jobs each tick.
    if run_async and settings.cron_enabled:
        scheduler.CronScheduler(db, docker, settings, crypto,
                                settings.cron_tick_seconds, on_event=notify_event).start()

    # One-shot backfill of Cloudflare custom hostnames for pre-existing custom
    # domains (run off-thread so a slow/unreachable CF API never blocks boot).
    if run_async and cloudflare.configured:
        threading.Thread(target=_backfill_certs, daemon=True).start()

    if run_async and settings.backup_enabled:
        from koyracloud import backup
        dbf = backup.sqlite_file(settings.db_url)
        if dbf:
            app.state.backups = backup.BackupLoop(
                dbf, backup.backup_dir_for(dbf, settings.backup_dir),
                settings.backup_interval_hours * 3600, settings.backup_keep)
            app.state.backups.start()

    if run_async:
        # Build threads die with their process. Snapshot the non-terminal deploys
        # that predate this process now, then sweep after a delay: the old task
        # may still be running them (start-first update), which shows as a
        # growing log. Fail the dead ones and re-deploy apps that had a recent
        # build in flight.
        sweep_snapshot = snapshot_active_deploys(db, dt.datetime.now(dt.timezone.utc))

        def _orphan_sweep() -> None:
            time.sleep(settings.orphan_sweep_delay)
            try:
                for app_id, ref, rebuild, image in fail_orphaned_deploys(
                        db, settings.build_timeout, sweep_snapshot):
                    with db.session() as s:
                        d = Deploy(app_id=app_id, ref=ref, status="pending",
                                   rebuild=rebuild, image=image)
                        s.add(d)
                        s.commit()
                        new_id = d.id
                    schedule(new_id)
            except Exception as e:  # noqa: BLE001 — best-effort; never block startup
                print(f"[koyra] orphan sweep failed: {e}", flush=True)

        if sweep_snapshot:
            threading.Thread(target=_orphan_sweep, daemon=True).start()

    app.state.db = db
    app.state.settings = settings
    return app
