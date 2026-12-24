"""Parsing and validation of a consumer repo's ``.paas/app.yaml``.

This is the control-plane view of the manifest — it must agree with what the
runtime entrypoint reads. The entrypoint cares about build/predeploy/start; the
control plane additionally needs port/subdomain/healthcheck/persist/env/secrets
to render the Docker stack, plus any background workers, cron jobs, and whether
the app wants the shared Redis bus.
"""
from __future__ import annotations

import difflib
import posixpath
import re

import yaml
from croniter import croniter
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

# A worker/cron name becomes a Swarm service-name suffix, so keep it a strict
# DNS label (same rule the API enforces on app names).
_PROC_NAME = re.compile(r"^[a-z0-9]([a-z0-9-]{0,38}[a-z0-9])?$")


def _valid_proc_name(v: str) -> str:
    if not _PROC_NAME.fullmatch(v):
        raise ValueError(
            "name must be lowercase letters/digits/hyphens (1-40 chars, "
            "no leading/trailing hyphen)")
    if v == "web":
        raise ValueError("'web' is reserved for the app's main process")
    return v


class _Section(BaseModel):
    """Keeps unknown keys, so that ``unknown_keys`` can report them. The next
    release refuses them (#93)."""
    model_config = ConfigDict(extra="allow")

    @model_validator(mode="before")
    @classmethod
    def _text_keys(cls, data):
        # YAML reads `on:` as True, and pydantic refuses to keep such a key.
        return {str(k): v for k, v in data.items()} if isinstance(data, dict) else data


class Worker(_Section):
    """An always-on background process run from the app's image — no HTTP port,
    no Traefik router. One Swarm service per worker."""
    name: str
    start: str
    replicas: int = 1
    cpu: str = ""                     # falls back to the instance default
    memory: str = ""
    cpu_reserve: str = ""             # reserved for the scheduler; none when blank
    memory_reserve: str = ""

    _v_name = field_validator("name")(_valid_proc_name)

    @field_validator("start")
    @classmethod
    def _start_nonempty(cls, v: str) -> str:
        if not v.strip():
            raise ValueError("worker start command must not be empty")
        return v

    @field_validator("replicas")
    @classmethod
    def _replicas_pos(cls, v: int) -> int:
        if v < 1:
            raise ValueError("worker replicas must be >= 1")
        return v


class CronJob(_Section):
    """A command run from the app's image on a schedule (5-field cron, UTC),
    launched to completion each tick by the control-plane scheduler."""
    name: str
    schedule: str
    command: str

    _v_name = field_validator("name")(_valid_proc_name)

    @field_validator("schedule")
    @classmethod
    def _schedule_valid(cls, v: str) -> str:
        if not croniter.is_valid(v):
            raise ValueError(f"invalid cron schedule: {v!r}")
        return v

    @field_validator("command")
    @classmethod
    def _command_nonempty(cls, v: str) -> str:
        if not v.strip():
            raise ValueError("cron command must not be empty")
        return v


class Notify(_Section):
    """Where to push deploy-failure signals (issue #61). ``on_failure`` is a
    machine-readable webhook: on a failed deploy koyracloud POSTs failure JSON
    to it best-effort (the structured sibling of the email alert)."""
    on_failure: str = ""              # http(s) webhook fired on deploy failure

    @field_validator("on_failure")
    @classmethod
    def _http_url(cls, v: str) -> str:
        if v and not (v.startswith("http://") or v.startswith("https://")):
            raise ValueError("notify.on_failure must be an http:// or https:// URL")
        return v


def top_dir(path: str) -> str:
    """The first directory of a persist entry: data for ./data/, data and data/db."""
    return posixpath.normpath(path.lstrip("/")).split("/")[0]


class Manifest(_Section):
    name: str
    runtime: str = "python+node"
    subdomain: str = ""               # full host; if blank, control plane derives one
    # Path to the repo's own Dockerfile (relative to repo root). When set — or
    # runtime is "dockerfile" — koyracloud builds that Dockerfile as-is instead
    # of generating one, then runs the resulting image. build/start are ignored.
    dockerfile: str = ""
    root: str = ""                    # build-context subdir for monorepo apps (blank = repo root)
    port: int = 8000
    build: list[str] = Field(default_factory=list)
    predeploy: list[str] = Field(default_factory=list)
    start: str = ""                   # required except for static / dockerfile
    static_dir: str = ""              # static runtime: dir to serve (auto-detected if blank)
    # static runtime only. spa: True = always index.html fallback; False = real
    # 404s (404.html if present, else bare); None = auto (404.html present -> 404s,
    # else SPA fallback). headers: extra response headers sent on every response.
    spa: bool | None = None
    headers: dict[str, str] = Field(default_factory=dict)
    persist: list[str] = Field(default_factory=list)
    # Like persist, but on the disk of the node the app is pinned to, not on the
    # NFS. For SQLite and other files that need real locks (#109).
    persist_local: list[str] = Field(default_factory=list)
    cpu: str = ""                     # e.g. "0.5"; falls back to the instance default
    memory: str = ""                  # e.g. "256M"; falls back to the instance default
    # Reservations: what swarm sets aside on a node before placing the service,
    # so it counts them when choosing a node. Blank = no reservation.
    cpu_reserve: str = ""             # e.g. "0.25"
    memory_reserve: str = ""          # e.g. "384M"
    healthcheck: str = ""             # path, e.g. /health
    # Copies of the web process. Set here, not with `docker service scale`:
    # every deploy renders the whole service spec, so a hand-set count is
    # reset to this one (issue #112).
    replicas: int = 1
    env: dict[str, str] = Field(default_factory=dict)
    secrets: list[str] = Field(default_factory=list)
    # Background work, all run from the same image as the web process.
    redis: bool = False               # provision a shared-Redis ACL user + inject REDIS_URL
    workers: list[Worker] = Field(default_factory=list)
    cron: list[CronJob] = Field(default_factory=list)
    notify: Notify | None = None      # deploy-failure webhook (issue #61)

    @field_validator("runtime")
    @classmethod
    def _runtime_valid(cls, v: str) -> str:
        if v not in {"python", "node", "python+node", "static", "dockerfile", "go"}:
            raise ValueError(
                f"runtime must be python|node|python+node|static|dockerfile|go, got {v!r}")
        return v

    @property
    def uses_dockerfile(self) -> bool:
        """True when a repo Dockerfile (explicit path or runtime: dockerfile)
        owns the build + run, so koyracloud builds it as-is."""
        return bool(self.dockerfile) or self.runtime == "dockerfile"

    @model_validator(mode="after")
    def _defaults(self):
        if not self.uses_dockerfile and self.runtime not in ("static", "go") and not self.start:
            raise ValueError("start is required (except for runtime: static / go / dockerfile)")
        if self.runtime == "static" and not self.healthcheck:
            self.healthcheck = "/"   # the static server answers / with 200
        if self.runtime == "go" and self.healthcheck:
            raise ValueError(
                "healthcheck is not supported for runtime: go — the probe execs "
                "python3 inside the container, and the distroless runner image has "
                "none; drop healthcheck (or bring your own Dockerfile with python3)")
        if self.runtime == "go" and self.predeploy:
            raise ValueError(
                "predeploy is not supported for runtime: go — the distroless "
                "runner image has no shell to chain commands; do startup work "
                "(e.g. migrations) from the Go binary itself")
        if both := {top_dir(d) for d in self.persist} & {*self.persist_local, *(self.persist_local and ["."])}:
            raise ValueError(f"in both persist and persist_local: {', '.join(sorted(both))}")
        # Worker + cron names share one namespace (they become distinct service
        # names) and must be unique so status/logs/launch are unambiguous.
        names = [w.name for w in self.workers] + [c.name for c in self.cron]
        dupes = {n for n in names if names.count(n) > 1}
        if dupes:
            raise ValueError(f"duplicate worker/cron name(s): {', '.join(sorted(dupes))}")
        return self

    @field_validator("replicas")
    @classmethod
    def _replicas_pos(cls, v: int) -> int:
        if v < 1:
            raise ValueError("replicas must be >= 1")
        return v

    @field_validator("name")
    @classmethod
    def _name_valid(cls, v: str) -> str:
        if not v or not all(c.isalnum() or c in "-_" for c in v):
            raise ValueError("name must be non-empty alphanumeric/-/_")
        return v

    @field_validator("persist_local")
    @classmethod
    def _persist_local_dirs(cls, v: list[str]) -> list[str]:
        for d in v:
            if not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]*", d) or v.count(d) > 1:   # part of a volume name
                raise ValueError(f"persist_local: {d!r} must be one directory at the top of the "
                                 "app, like data, and listed once")
        return v

    @field_validator("root")
    @classmethod
    def _root_safe(cls, v: str) -> str:
        # Must stay inside the cloned repo: relative, no parent escapes.
        if v.startswith("/") or ".." in v.split("/"):
            raise ValueError("root must be a relative subdirectory within the repo")
        return v.strip("/")


def parse_manifest(text: str) -> Manifest:
    data = yaml.safe_load(text)
    if not isinstance(data, dict):
        raise ValueError("manifest must be a YAML mapping")
    return Manifest.model_validate(data)


def unknown_keys(manifest: Manifest) -> list[str]:
    """One line for each key that koyracloud does not know. Such a key does
    nothing: `worker:` for `workers:` removes the workers of the app."""
    sections: list[tuple[str, _Section]] = [("", manifest)]
    sections += [(f"workers.{w.name}.", w) for w in manifest.workers]
    sections += [(f"cron.{c.name}.", c) for c in manifest.cron]
    if manifest.notify:
        sections.append(("notify.", manifest.notify))
    lines = []
    for where, section in sections:
        for key in map(str, section.model_extra or {}):
            close = difflib.get_close_matches(key.lower(), type(section).model_fields, 1)
            lines.append(f"unknown key {where + key!r} is ignored"
                         + (f". Did you mean {close[0]!r}?" if close else ""))
    return lines
