"""Pydantic request/response schemas for the REST API."""
from __future__ import annotations

import datetime as dt
import re
from typing import Annotated, Literal

from pydantic import BaseModel, Field, PlainSerializer, field_validator, model_validator

_SAFE_REF = re.compile(r"^[A-Za-z0-9._/-]+$")
# Loose email shape — enough to reject garbage without pulling in email-validator.
_EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
# App name becomes a DNS label, a Traefik router/service name, and an NFS path
# segment — keep it strictly lowercase-alnum + hyphen, no dots/slashes/underscores.
_DNS_LABEL = re.compile(r"^[a-z0-9]([a-z0-9-]{0,38}[a-z0-9])?$")


def utc_iso(v: dt.datetime | None) -> str | None:
    """The one way a time leaves the API: ISO 8601 in UTC, zone included
    (``2026-12-24T10:15:00Z``). SQLite returns datetimes without a zone (they
    were stored as UTC), and JavaScript reads a zoneless string as the viewer's
    local time, so every time in the dashboard was off by their UTC offset
    (#170). Every time field in a response goes through here."""
    if v is None:
        return None
    v = v.replace(tzinfo=dt.timezone.utc) if v.tzinfo is None else v.astimezone(dt.timezone.utc)
    return v.isoformat().replace("+00:00", "Z")


# For response models: a datetime that serialises through ``utc_iso``.
UTCDatetime = Annotated[dt.datetime, PlainSerializer(utc_iso, return_type=str)]


def _check_name(v: str) -> str:
    if not _DNS_LABEL.fullmatch(v):
        raise ValueError("name must be lowercase letters/digits/hyphens "
                         "(1-40 chars, no leading/trailing hyphen)")
    return v


def _check_repo_url(v: str) -> str:
    if v.startswith("-") or not (v.startswith("https://") or v.startswith("git@")):
        raise ValueError("repo_url must be an https:// or git@ URL")
    return v


_HTTPS_REPO = re.compile(r"https://(?:[^/?#]*@)?([^/?#@]+)(/[^?#@]*)?(?:[?#][^@]*)?")


def strip_url_login(url: str) -> str:
    """A repo URL without its login: ``https://user:token@host/x`` becomes
    ``https://host/x``. The query goes too, it can hold a token. A URL too odd
    to split safely is hidden whole."""
    if m := _HTTPS_REPO.fullmatch(url):
        return f"https://{m[1]}{m[2] or ''}"
    if url.startswith("git@") and url.count("@") == 1:   # ssh: "git" is no secret
        return url
    return "(hidden)"


def _check_ref(v: str) -> str:
    if v.startswith("-") or not _SAFE_REF.fullmatch(v):
        raise ValueError("ref/branch contains unsafe characters")
    return v


class AppCreate(BaseModel):
    name: str
    repo_url: str
    branch: str = "main"
    auto_deploy: bool = False

    _v_name = field_validator("name")(_check_name)
    _v_repo = field_validator("repo_url")(_check_repo_url)
    _v_branch = field_validator("branch")(_check_ref)


class DeployOut(BaseModel):
    id: int
    app_id: int
    status: str
    ref: str
    commit: str
    created_at: UTCDatetime
    finished_at: UTCDatetime | None

    model_config = {"from_attributes": True}


class AppOut(BaseModel):
    id: int
    name: str
    repo_url: str
    branch: str
    auto_deploy: bool
    webhook_seen_at: UTCDatetime | None = None
    webhook_rejected_at: UTCDatetime | None = None
    created_at: UTCDatetime
    latest_status: str | None = None
    last_deployed_at: UTCDatetime | None = None
    primary_host: str | None = None
    pinned: bool = False
    pinned_node: str | None = None  # recorded node once learned (null until then)
    owner_login: str = ""
    local_node: str | None = None   # holds the persist_local directories
    local_dirs: list[str] = []

    model_config = {"from_attributes": True}


class EnvVarIn(BaseModel):
    key: str
    value: str


class SecretIn(BaseModel):
    key: str
    value: str


class AnalyticsIn(BaseModel):
    """No default: a misspelled key used to turn analytics on (#99)."""
    enabled: bool


class NotifyIn(BaseModel):
    """No default: a missing or misspelled key used to clear the address (#97)."""
    notify_email: str   # "" turns the app's own alerts off


class DeployTrigger(BaseModel):
    # Same guard as AppCreate.branch: this ref reaches `git clone`/`git fetch`
    # as an argument, so a leading "-" would be read as an option, not a ref.
    ref: str | None = None
    rebuild: bool = False       # do not reuse an image or the build cache

    @field_validator("ref")
    @classmethod
    def _v_ref(cls, v: str | None) -> str | None:
        # None and "" both mean "use the app's branch" — only a real value is checked.
        return _check_ref(v) if v else v


class RollbackRequest(BaseModel):
    deploy_id: int


class AppUpdate(BaseModel):
    # repo_url gets the same guard as AppCreate's — it reaches `git clone` as an
    # argument, so a leading "-" would be read as an option, not a URL. The
    # deployer re-checks it at clone time (deployer.validate_repo_ref, an
    # identical test) so a value that got in another way is still caught there.
    repo_url: str | None = None
    branch: str | None = None
    auto_deploy: bool | None = None
    pinned: bool | None = None

    @field_validator("repo_url")
    @classmethod
    def _vr(cls, v):
        return _check_repo_url(v) if v is not None else v

    @field_validator("branch")
    @classmethod
    def _vb(cls, v):
        return _check_ref(v) if v is not None else v


class AllowedUserIn(BaseModel):
    login: str

    @field_validator("login")
    @classmethod
    def _vl(cls, v: str) -> str:
        v = v.strip().lstrip("@")
        if not v or not all(c.isalnum() or c == "-" for c in v):
            raise ValueError("invalid GitHub login")
        return v


class ApiTokenExpiryIn(BaseModel):
    """No default: an empty body must not mean "never expires"."""
    expires_in_days: int | None = Field(ge=1, le=3650)   # from now; None = no expiry


class ApiTokenIn(BaseModel):
    """A new service token. The caller's identity becomes ``token:<name>``, so
    the name is a plain slug. ``scope`` has no default: nobody should get an
    admin token by leaving a field out."""
    name: str
    scope: Literal["admin", "read"]
    expires_in_days: int | None = Field(default=None, ge=1, le=3650)   # None = no expiry
    app_ids: list[int] | None = Field(default=None, min_length=1)   # None = every app

    @field_validator("name")
    @classmethod
    def _vn(cls, v: str) -> str:
        v = v.strip().lower()
        if not v or len(v) > 64 or not all(c.isalnum() or c in "-_" for c in v):
            raise ValueError("name: letters, digits, '-' and '_' only (max 64)")
        return v

    @model_validator(mode="after")
    def _limits(self) -> "ApiTokenIn":
        if self.scope == "admin" and self.app_ids is not None:   # it would not be enforced
            raise ValueError("an admin token cannot be limited to some apps")
        # A forgotten or misspelled field must not make a read token that lasts for good.
        if self.scope != "admin" and "expires_in_days" not in self.model_fields_set:
            raise ValueError("expires_in_days is missing: a number of days, or null for no expiry")
        return self


class WaitlistIn(BaseModel):
    """Public managed-koyracloud waitlist signup. ``site_count`` is the ICP
    qualifier; Literal makes a bad bucket a 422 with no extra code."""
    email: str
    site_count: Literal["1-2", "3-9", "10+"]

    @field_validator("email")
    @classmethod
    def _ve(cls, v: str) -> str:
        v = v.strip().lower()
        if not _EMAIL.fullmatch(v):
            raise ValueError("invalid email")
        return v


class DomainIn(BaseModel):
    host: str

    @field_validator("host")
    @classmethod
    def _vh(cls, v: str) -> str:
        v = v.strip().lower().rstrip(".")
        if not v or v.startswith("-") or " " in v or "/" in v or "." not in v:
            raise ValueError("host must be a valid domain name")
        if not all(c.isalnum() or c in ".-" for c in v):
            raise ValueError("host contains invalid characters")
        return v


class DnsRecord(BaseModel):
    """A CNAME the customer adds at their own registrar (traffic / DCV)."""
    type: str
    name: str
    value: str


class DomainOut(BaseModel):
    id: int
    host: str
    is_primary: bool
    dns_ok: bool | None = None  # resolves to the homelab IP (None = unknown)
    # Cloudflare-for-SaaS custom-hostname status (defaults when CF isn't managing it)
    verified: bool = False      # cert is active at the edge
    ssl_status: str | None = None
    problem: str = ""           # why the state or the records are not complete
    records: list[DnsRecord] = []  # CNAMEs the customer must add at their registrar

    model_config = {"from_attributes": True}
