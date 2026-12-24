"""Database models for the control plane's own state."""
from __future__ import annotations

import datetime as dt

from sqlalchemy import DateTime, ForeignKey, String, Text, UniqueConstraint, false
from sqlalchemy.orm import Mapped, mapped_column, relationship

from koyracloud.db import Base


def _now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


# Deploy lifecycle states.
DEPLOY_STATUSES = ("pending", "building", "deploying", "live", "failed", "rolled_back", "superseded")


class App(Base):
    __tablename__ = "apps"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    repo_url: Mapped[str] = mapped_column(String(512))
    branch: Mapped[str] = mapped_column(String(128), default="main")
    # Random slug appended to the default in-zone host (<name>-<token>.<apps_domain>)
    # so app names never collide and the URL isn't trivially enumerable.
    subdomain_token: Mapped[str] = mapped_column(String(16), default="", index=True)
    auto_deploy: Mapped[bool] = mapped_column(default=False)
    # Last time a verified GitHub webhook (ping/push/workflow_run) arrived for
    # this repo. Null means the repo's webhook was never set up, so auto-deploy
    # can't fire — the UI warns on that combination.
    webhook_seen_at: Mapped[dt.datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True, default=None)
    # Last time a delivery for this repo was REJECTED (bad HMAC signature).
    # Set means the hook is wired up but its secret doesn't match ours, which
    # otherwise looks exactly like no hook at all — auto-deploy never fires and
    # nothing says why. Cleared by the next delivery that verifies.
    webhook_rejected_at: Mapped[dt.datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True, default=None)
    owner_login: Mapped[str] = mapped_column(String(128), default="", index=True)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=_now)

    env_vars: Mapped[list["EnvVar"]] = relationship(
        back_populates="app", cascade="all, delete-orphan")
    secrets: Mapped[list["Secret"]] = relationship(
        back_populates="app", cascade="all, delete-orphan")
    deploys: Mapped[list["Deploy"]] = relationship(
        back_populates="app", cascade="all, delete-orphan",
        order_by="Deploy.id.desc()")
    domains: Mapped[list["Domain"]] = relationship(
        back_populates="app", cascade="all, delete-orphan",
        order_by="Domain.is_primary.desc(), Domain.id")
    analytics: Mapped["AppAnalytics | None"] = relationship(
        cascade="all, delete-orphan", uselist=False)
    notify: Mapped["AppNotify | None"] = relationship(
        cascade="all, delete-orphan", uselist=False)
    pin: Mapped["AppPin | None"] = relationship(
        cascade="all, delete-orphan", uselist=False)
    members: Mapped[list["AppMember"]] = relationship(
        back_populates="app", cascade="all, delete-orphan")


class AppMember(Base):
    """A login besides the owner who can see and operate an app — a teammate
    on the repo. Members deploy and edit env/secrets/domains; deleting the app
    or changing its members stays with the owner and admins."""
    __tablename__ = "app_members"
    __table_args__ = (UniqueConstraint("app_id", "login"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    app_id: Mapped[int] = mapped_column(ForeignKey("apps.id"), index=True)
    login: Mapped[str] = mapped_column(String(128), index=True)  # lowercase GitHub login
    app: Mapped["App"] = relationship(back_populates="members")


class Domain(Base):
    __tablename__ = "domains"
    __table_args__ = (UniqueConstraint("host"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    app_id: Mapped[int] = mapped_column(ForeignKey("apps.id"))
    host: Mapped[str] = mapped_column(String(255), index=True)
    is_primary: Mapped[bool] = mapped_column(default=False)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=_now)
    app: Mapped[App] = relationship(back_populates="domains")
    cert: Mapped["DomainCert | None"] = relationship(
        cascade="all, delete-orphan", uselist=False)


class EnvVar(Base):
    __tablename__ = "env_vars"
    __table_args__ = (UniqueConstraint("app_id", "key"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    app_id: Mapped[int] = mapped_column(ForeignKey("apps.id"))
    key: Mapped[str] = mapped_column(String(128))
    value: Mapped[str] = mapped_column(Text, default="")
    app: Mapped[App] = relationship(back_populates="env_vars")


class Secret(Base):
    __tablename__ = "secrets"
    __table_args__ = (UniqueConstraint("app_id", "key"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    app_id: Mapped[int] = mapped_column(ForeignKey("apps.id"))
    key: Mapped[str] = mapped_column(String(128))
    value_encrypted: Mapped[str] = mapped_column(Text)  # Fernet token, never plaintext
    app: Mapped[App] = relationship(back_populates="secrets")


class Deploy(Base):
    __tablename__ = "deploys"

    id: Mapped[int] = mapped_column(primary_key=True)
    app_id: Mapped[int] = mapped_column(ForeignKey("apps.id"))
    status: Mapped[str] = mapped_column(String(16), default="pending", index=True)
    ref: Mapped[str] = mapped_column(String(128), default="main")
    commit: Mapped[str] = mapped_column(String(40), default="")
    log: Mapped[str] = mapped_column(Text, default="")
    # The image that went live. Set from the start when a deploy must reuse one (a
    # redeploy of an old deploy, a new route): a commit can have several images.
    image: Mapped[str] = mapped_column(String(255), default="", server_default="")
    # Build again, without the cache. Kept here to survive a restart.
    rebuild: Mapped[bool] = mapped_column(default=False, server_default=false())
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=_now)
    finished_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    app: Mapped[App] = relationship(back_populates="deploys")


class BuiltImage(Base):
    """Registry images already built+pushed for an app, keyed by full tag.

    The tag encodes every build input — git commit, a hash of the build-args
    (NEXT_PUBLIC_*/VITE_* etc. inlined at build time) and, for a generated
    Dockerfile, the base image; a forced rebuild adds "-r<deploy id>" — so a deploy can skip the
    rebuild only when an image with the *identical* inputs exists. Changing a
    build-time env var yields a new tag, forcing a rebuild even at the same
    commit. Its own table (create_all never ALTERs `deploys`).
    """
    __tablename__ = "built_images"

    id: Mapped[int] = mapped_column(primary_key=True)
    app_id: Mapped[int] = mapped_column(ForeignKey("apps.id"), index=True)
    tag: Mapped[str] = mapped_column(String(255), index=True)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=_now)


class User(Base):
    __tablename__ = "users"

    id: Mapped[int] = mapped_column(primary_key=True)
    github_login: Mapped[str] = mapped_column(String(128), unique=True, index=True)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=_now)
    # GitHub App user token captured at login when GITHUB_APP_SLUG is set
    # (Fernet, never plaintext). Lists and clones the repos the user installed
    # the App on. expires_at None = non-expiring token (App setting).
    github_token_encrypted: Mapped[str] = mapped_column(Text, default="")
    github_refresh_encrypted: Mapped[str] = mapped_column(Text, default="")
    github_token_expires_at: Mapped[dt.datetime | None] = mapped_column(
        DateTime(timezone=True))


class UptimeState(Base):
    """Current up/down state per app (kept in its own table so create_all can
    add it without altering the apps table)."""
    __tablename__ = "uptime_state"

    app_id: Mapped[int] = mapped_column(ForeignKey("apps.id"), primary_key=True)
    up: Mapped[bool | None] = mapped_column(default=None)   # None = unknown
    up_since: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    last_checked: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    consecutive_fail: Mapped[int] = mapped_column(default=0)


class UptimeSample(Base):
    """Periodic probe results, for uptime % and a sparkline. Pruned over time."""
    __tablename__ = "uptime_samples"

    id: Mapped[int] = mapped_column(primary_key=True)
    app_id: Mapped[int] = mapped_column(ForeignKey("apps.id"), index=True)
    ts: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=_now, index=True)
    ok: Mapped[bool] = mapped_column()


class AppAnalytics(Base):
    """Per-app analytics site token + opt-out flag (own table; no apps ALTER)."""
    __tablename__ = "app_analytics"

    app_id: Mapped[int] = mapped_column(ForeignKey("apps.id"), primary_key=True)
    token: Mapped[str] = mapped_column(String(32), unique=True, index=True)
    enabled: Mapped[bool] = mapped_column(default=True)


class AppNotify(Base):
    """Per-app notification recipient + recorded owner (own table; no apps ALTER)."""
    __tablename__ = "app_notify"

    app_id: Mapped[int] = mapped_column(ForeignKey("apps.id"), primary_key=True)
    owner_login: Mapped[str] = mapped_column(String(128), default="")
    notify_email: Mapped[str] = mapped_column(String(255), default="")


class DomainCert(Base):
    """Cloudflare-for-SaaS custom-hostname state for a custom domain (own table
    keyed by domain_id so create_all can add it without altering ``domains``).
    Only created for domains registered with Cloudflare; the auto-subdomain and
    domains added while Cloudflare is unconfigured have no row."""
    __tablename__ = "domain_certs"

    domain_id: Mapped[int] = mapped_column(ForeignKey("domains.id"), primary_key=True)
    cf_hostname_id: Mapped[str] = mapped_column(String(64), default="")
    ssl_status: Mapped[str] = mapped_column(String(32), default="")
    ownership_status: Mapped[str] = mapped_column(String(32), default="")
    dcv_target: Mapped[str] = mapped_column(String(255), default="")
    # Fallback TXT record Cloudflare returns when HTTP ownership validation
    # doesn't auto-pass (rare with a proxied traffic CNAME). Surfaced to the
    # customer only while ownership is still pending.
    ownership_name: Mapped[str] = mapped_column(String(255), default="")
    ownership_value: Mapped[str] = mapped_column(String(255), default="")
    last_checked: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))


class Hit(Base):
    """A single pageview recorded by the first-party beacon."""
    __tablename__ = "hits"

    id: Mapped[int] = mapped_column(primary_key=True)
    app_id: Mapped[int] = mapped_column(ForeignKey("apps.id"), index=True)
    ts: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=_now, index=True)
    path: Mapped[str] = mapped_column(String(512), default="/")
    referrer: Mapped[str] = mapped_column(String(512), default="")
    visitor: Mapped[str] = mapped_column(String(32), index=True)  # daily-rotated hash


class AllowedUser(Base):
    """An invited member (in addition to the env-configured admins). Admins
    manage this list from the UI; members may sign in and use the platform."""
    __tablename__ = "allowed_users"

    id: Mapped[int] = mapped_column(primary_key=True)
    login: Mapped[str] = mapped_column(String(128), unique=True, index=True)
    added_by: Mapped[str] = mapped_column(String(128), default="")
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=_now)


class AppRedis(Base):
    """An app's stable shared-Redis credential. The password is generated once
    and stored encrypted so the injected ``REDIS_URL`` is the same across
    redeploys. Only apps with ``redis: true`` get a row (own table; no apps
    ALTER). The ACL user on the shared instance is named ``username`` and scoped
    to the ``<app>:*`` key + channel prefix."""
    __tablename__ = "app_redis"

    app_id: Mapped[int] = mapped_column(ForeignKey("apps.id"), primary_key=True)
    username: Mapped[str] = mapped_column(String(128))
    password_encrypted: Mapped[str] = mapped_column(Text)  # Fernet token, never plaintext


class CronJob(Base):
    """A cron job declared in the app's manifest, persisted on each successful
    deploy so the scheduler can read schedules without re-cloning the repo.
    Upserted by (app_id, name); rows whose name leaves the manifest are removed."""
    __tablename__ = "cron_jobs"
    __table_args__ = (UniqueConstraint("app_id", "name"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    app_id: Mapped[int] = mapped_column(ForeignKey("apps.id"), index=True)
    name: Mapped[str] = mapped_column(String(64))
    schedule: Mapped[str] = mapped_column(String(128))  # 5-field cron, UTC
    command: Mapped[str] = mapped_column(Text)
    enabled: Mapped[bool] = mapped_column(default=True)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=_now)
    last_run_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    # The last alert said "failed" (and no "works again" since).
    alerted: Mapped[bool] = mapped_column(default=False, server_default=false())
    runs: Mapped[list["CronRun"]] = relationship(
        back_populates="job", cascade="all, delete-orphan", order_by="CronRun.id.desc()")


class CronRun(Base):
    """One launch of a cron job: status, exit code, captured output."""
    __tablename__ = "cron_runs"

    id: Mapped[int] = mapped_column(primary_key=True)
    cron_job_id: Mapped[int] = mapped_column(ForeignKey("cron_jobs.id"), index=True)
    status: Mapped[str] = mapped_column(String(16), default="running", index=True)
    exit_code: Mapped[int | None] = mapped_column(default=None)
    log: Mapped[str] = mapped_column(Text, default="")
    started_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=_now)
    finished_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    job: Mapped[CronJob] = relationship(back_populates="runs")


class Waitlist(Base):
    """A prospective managed-koyracloud user who joined the waitlist from the
    public landing page — a demand-validation signal collected before any paid
    product exists. ``email`` is unique so a re-submit is a quiet no-op;
    ``site_count`` is the ICP qualifier bucket ("1-2"/"3-9"/"10+"). Own table so
    create_all adds it without altering anything."""
    __tablename__ = "waitlist"

    id: Mapped[int] = mapped_column(primary_key=True)
    email: Mapped[str] = mapped_column(String(255), unique=True, index=True)
    site_count: Mapped[str] = mapped_column(String(16), default="")
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=_now)


class AppPin(Base):
    """Pins a stateful app to a single swarm node. Presence of the row = pinned;
    ``node`` is the recorded hostname the app runs on (empty until the first
    pinned deploy reads back where swarm placed it). From then on the stack
    carries a ``node.hostname ==`` constraint so a reschedule can't orphan the
    app's node-local data. Own table so create_all adds it without altering the
    apps table."""
    __tablename__ = "app_pins"

    app_id: Mapped[int] = mapped_column(ForeignKey("apps.id"), primary_key=True)
    node: Mapped[str] = mapped_column(String(255), default="")


class AppLocalData(Base):
    """Where an app's ``persist_local`` directories are. Written before the first
    deploy that uses them, and checked by every later one: the pin can be turned
    off, or an older manifest rolled back, and the app would start empty (#109)."""
    __tablename__ = "app_local_data"

    app_id: Mapped[int] = mapped_column(ForeignKey("apps.id"), primary_key=True)
    node: Mapped[str] = mapped_column(String(255))
    dirs: Mapped[str] = mapped_column(Text)   # JSON list


class ApiToken(Base):
    """A service token for the control-plane API (``Authorization: Bearer``).
    Only the sha256 of the token is stored; the token itself is shown once, at
    creation. The caller's identity is ``token:<name>``, so ``name`` is unique
    for good, revoked rows included. Created and revoked by admins on the Team
    page. ``scope`` decides what it may do: see ``auth.TOKEN_SCOPES``."""
    __tablename__ = "api_tokens"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    token_sha256: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    created_by: Mapped[str] = mapped_column(String(128), default="")
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=_now)
    last_used_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    revoked_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    # "admin" or a key of auth.TOKEN_SCOPES. The default "" is refused, so a row
    # written without a scope by mistake is useless, not an admin.
    scope: Mapped[str] = mapped_column(String(16), default="", server_default="")
    # Required for every scope but admin. Null on an admin token: no expiry.
    expires_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    # "" = every app, else a JSON list of the app ids the token may see. "[]" is
    # no app at all: deleting a token's last app must not open up the others.
    app_ids: Mapped[str] = mapped_column(Text, default="", server_default="")


class ApiTokenEvent(Base):
    """A refused call or a write made with an API token, for the Team page. Plain
    reads go to the log stream only: a row for each would fight the deploy log
    for SQLite's write lock (#127)."""
    __tablename__ = "api_token_events"

    id: Mapped[int] = mapped_column(primary_key=True)
    at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=_now)
    token_name: Mapped[str] = mapped_column(String(64), index=True)
    method: Mapped[str] = mapped_column(String(8))
    route: Mapped[str] = mapped_column(String(255))   # the template, not the URL
    status: Mapped[int] = mapped_column()
    client_ip: Mapped[str] = mapped_column(String(64), default="")
    reason: Mapped[str] = mapped_column(String(64), default="")   # why it was refused
