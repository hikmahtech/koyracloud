"""Deploy orchestration: clone/pull → read manifest → render stack → deploy →
record. Runs in a background thread; appends log lines to the Deploy row so the
SSE endpoint can stream them.
"""
from __future__ import annotations

import base64
import contextlib
import datetime as dt
import hashlib
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import threading
import time
import traceback
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterator

import httpx
from sqlalchemy import func, text
from sqlalchemy.exc import OperationalError

from koyracloud import github, redact, redisbus
from koyracloud.build_hints import detect_log_hints
from koyracloud.config import Settings
from koyracloud.crypto import CryptoBox
from koyracloud.db import Database
from koyracloud.docker_ctl import DockerControl, DockerUnavailable
from koyracloud.dockerfile import ARG_NAME, render_dockerfile
from koyracloud.healthcheck_preflight import detect_healthcheck_hint, missing_healthcheck_hint
from koyracloud.manifest import Manifest, parse_manifest, top_dir, unknown_keys
from koyracloud.models import App, AppAnalytics, AppLocalData, AppPin, BuiltImage, CronJob, Deploy
from koyracloud.notifier import AlertStats
from koyracloud.stack_render import local_volume, render_stack, worker_service_name


_SAFE_REF = re.compile(r"^[A-Za-z0-9._/-]+$")


def validate_repo_ref(repo_url: str, ref: str) -> None:
    """Reject values that could smuggle git flags or unexpected transports.
    Defense-in-depth alongside the API-layer schema validation."""
    if repo_url.startswith("-") or not (
            repo_url.startswith("https://") or repo_url.startswith("git@")):
        raise ValueError(f"unsafe repo_url: {repo_url!r}")
    if ref.startswith("-") or not _SAFE_REF.match(ref):
        raise ValueError(f"unsafe git ref: {ref!r}")


def _auth_args(token: str) -> list[str]:
    """git -c args that pass the token via an Authorization header instead of
    embedding it in the URL (keeps it out of argv / process listings)."""
    if not token:
        return []
    cred = base64.b64encode(f"x-access-token:{token}".encode()).decode()
    return ["-c", f"http.extraHeader=Authorization: Basic {cred}"]


def _git(args: list[str], cwd: Path, check: bool = True) -> subprocess.CompletedProcess:
    """Run a git command, raising with the actual stderr on failure (so deploy
    logs show the real error, not just an exit code). Token args are scrubbed
    from any raised message."""
    r = subprocess.run(["git", *args], cwd=str(cwd), capture_output=True, text=True)
    if check and r.returncode != 0:
        shown = " ".join("-c http.extraHeader=***" if "extraHeader" in a else a
                         for a in args)
        raise RuntimeError(f"git {shown} failed: {(r.stderr or r.stdout).strip()}")
    return r


# Reserved app-secret name: a per-app GitHub token used ONLY to clone, never
# injected into the running container. Lets an app owner deploy a private repo
# the platform PAT can't see (the PAT owner isn't a collaborator).
GIT_TOKEN_SECRET = "KOYRA_GIT_TOKEN"

# Reserved app env var: the manifest to read, relative to the repo root, in
# place of .paas/app.yaml. Lets several apps deploy one repo with different
# manifests (a public demo and its customers' copies). Read by the deployer
# only, never passed to the build or the container.
MANIFEST_ENV = "KOYRA_MANIFEST"

_STATIC_DIRS = ("dist", "build", "public", "out", "_site")


def is_static_repo(repo: Path) -> bool:
    """Heuristic: a repo with an index.html (at root or in a common build dir)
    and no manifest is treated as a static site."""
    if (repo / "index.html").is_file():
        return True
    return any((repo / d / "index.html").is_file() for d in _STATIC_DIRS)


def resolve_manifest(dest: Path, app_name: str,
                     path: str = "") -> tuple[Manifest, bool]:
    """Read .paas/app.yaml, or — if absent and the repo looks static —
    synthesize a static manifest on the volume. Returns (manifest, synthesized).
    Raises FileNotFoundError with guidance if neither applies.

    ``path`` (the app's KOYRA_MANIFEST) names another manifest in the repo. It
    must exist: falling back to .paas/app.yaml would silently deploy the
    settings the app chose not to have."""
    if path:
        mp = (dest / path).resolve()
        dest_real = dest.resolve()
        if path.startswith("/") or not str(mp).startswith(str(dest_real) + os.sep):
            raise ValueError(f"{MANIFEST_ENV} '{path}' is not a path inside the repo")
        if not mp.is_file():
            raise FileNotFoundError(f"{MANIFEST_ENV} names {path}, which is not in the repo")
        return parse_manifest(mp.read_text()), False
    mp = dest / ".paas" / "app.yaml"
    if mp.is_file():
        return parse_manifest(mp.read_text()), False
    if is_static_repo(dest):
        mp.parent.mkdir(parents=True, exist_ok=True)
        mp.write_text(f"name: {app_name}\nruntime: static\n")
        return parse_manifest(mp.read_text()), True
    raise FileNotFoundError(
        "No .paas/app.yaml in the repo, and it doesn't look like a static site "
        "(no index.html found). Add a manifest — see the docs at /docs.")


def git_clone(repo_url: str, ref: str, token: str, dest: Path) -> str:
    """Clone or fetch the repo at ``dest`` (a local build dir) and check out
    ``ref``. Returns the resolved commit sha. The checkout is the docker build
    context and is removed after the image is built."""
    validate_repo_ref(repo_url, ref)
    auth = _auth_args(token)
    dest.mkdir(parents=True, exist_ok=True)
    if not (dest / ".git").is_dir():
        _git([*auth, "clone", "--no-single-branch", "--", repo_url, "."], dest)
    else:
        _git(["remote", "set-url", "origin", repo_url], dest)
        _git([*auth, "fetch", "--all", "--prune"], dest)
    _git(["checkout", ref], dest)
    _git([*auth, "pull", "--ff-only"], dest, check=False)
    return _git(["rev-parse", "HEAD"], dest).stdout.strip()


def _is_lock(e: OperationalError) -> bool:
    return "is locked" in str(e.orig)       # not a full disk or a read-only file


def _retry(write: Callable[[], None], tries: int = 4) -> None:
    """Run a database write again when the database is locked (#123). Each try
    already waits out SQLite's busy_timeout, so this gives up after a minute."""
    for left in reversed(range(tries)):
        try:
            return write()
        except OperationalError as e:
            if not left or not _is_lock(e):
                raise
            time.sleep(1)


class _DeployLog:
    """Batched deploy-log writer (#67): image pushes emit a line storm (one
    "Preparing/Pushing" per layer) and one UPDATE per line made deploys.log the
    DB's hottest write path. Lines buffer in memory and flush as ONE UPDATE
    every FLUSH_LINES lines or FLUSH_SECONDS seconds, whichever first. A call
    carrying a status change flushes immediately (building/deploying/live/failed
    must never lag), and _run_deploy flushes the tail on every exit path so a
    crashed build still shows its last lines. A locked database does not end the
    deploy: the lines and the status stay here for a later flush (#123). One
    instance per deploy, owned by that deploy's worker thread — no shared state."""

    FLUSH_LINES = 25
    FLUSH_SECONDS = 1.0
    LOCKED_SECONDS = 15.0       # after a lock: each try can block the build that long

    def __init__(self, db: Database, deploy_id: int):
        self.db = db
        self.deploy_id = deploy_id
        self._buf: list[str] = []
        self.status: str | None = None      # not written yet
        self._last_flush = time.monotonic()
        self._not_before = 0.0

    def emit(self, line: str, status: str | None = None) -> None:
        # Prefix every log line with a UTC wall-clock time so the build/deploy
        # log itself shows when each step ran (the deploy's date is in the
        # history row's created_at). ponytail: HH:MM:SS UTC — a deploy spans
        # seconds/minutes, so a per-line date would just repeat noise.
        self._buf.append(f"{dt.datetime.now(dt.timezone.utc):%H:%M:%S} {line}\n")
        now = time.monotonic()
        if status or (now >= self._not_before and (
                len(self._buf) >= self.FLUSH_LINES
                or now - self._last_flush >= self.FLUSH_SECONDS)):
            self.flush(status)

    def flush(self, status: str | None = None, last: bool = False) -> None:
        tries = 4 if status or last else 1
        status = self.status = status or self.status
        if not self._buf and not status:
            return
        chunk = "".join(self._buf)
        try:
            _retry(lambda: self._write(chunk, status), tries=tries)
            self._buf.clear()
            self.status = None
        except OperationalError as e:
            if not _is_lock(e):
                raise
            self._not_before = time.monotonic() + self.LOCKED_SECONDS
            print(f"[koyra] deploy #{self.deploy_id}: log not written yet: {e.orig}",
                  file=sys.stderr)
        self._last_flush = time.monotonic()

    def _write(self, chunk: str, status: str | None) -> None:
        # Atomic single-statement UPDATE (no prior SELECT): a read-then-write
        # in one transaction can hit SQLite's WAL read->write upgrade deadlock
        # (SQLITE_BUSY_SNAPSHOT, which busy_timeout does NOT retry) when a
        # concurrent connection — e.g. an app's analytics ingest — commits
        # between the SELECT and the UPDATE.
        with self.db.session() as s:
            if status:
                s.execute(text(
                    "UPDATE deploys SET log = COALESCE(log, '') || :l, "
                    "status = :st WHERE id = :i"),
                    {"l": chunk, "st": status, "i": self.deploy_id})
            else:
                s.execute(text(
                    "UPDATE deploys SET log = COALESCE(log, '') || :l "
                    "WHERE id = :i"),
                    {"l": chunk, "i": self.deploy_id})
            s.commit()


# Names that a build tool copies into the page.
PUBLIC_NAME = re.compile(r"(VITE|NEXT_PUBLIC|REACT_APP|PUBLIC|GATSBY|EXPO_PUBLIC)_")

# Deploy.image of a deploy that must keep the image that is live when it starts.
# Not looked up when it is queued: a rebuild may go live in between.
LIVE_IMAGE = "live"

# In a directory that was copied back from a node to the NFS, whole.
ON_NFS = ".koyra-on-nfs"

ACTIVE_STATUSES = ("pending", "building", "deploying")
ORPHAN_REASON = "control plane restarted during the build"


def _aware(t: dt.datetime) -> dt.datetime:
    return t if t.tzinfo else t.replace(tzinfo=dt.timezone.utc)


def is_in_flight(deploy: Deploy, build_timeout: int, now: dt.datetime | None = None) -> bool:
    """Non-terminal and younger than the build timeout (older ones are dead)."""
    if deploy.status not in ACTIVE_STATUSES:
        return False
    now = now or dt.datetime.now(dt.timezone.utc)
    return (now - _aware(deploy.created_at)).total_seconds() <= build_timeout


def snapshot_active_deploys(db: Database, started_at: dt.datetime) -> dict[int, int]:
    """Candidates for the orphan sweep: non-terminal deploys created before this
    process started, as {deploy_id: len(log)}. Taken at startup and compared
    again by fail_orphaned_deploys: a log that grew means another process (the
    old task during a start-first update) is still writing it."""
    with db.session() as s:
        rows = (s.query(Deploy.id, Deploy.created_at, func.length(Deploy.log))
                .filter(Deploy.status.in_(ACTIVE_STATUSES)).all())
    return {i: n or 0 for i, created, n in rows if _aware(created) < started_at}


def fail_orphaned_deploys(db: Database, build_timeout: int,
                          snapshot: dict[int, int]) -> list[tuple[int, str, bool, str]]:
    """Startup sweep: build threads die with their process. Mark failed every
    snapshot deploy that is still non-terminal and whose log has not grown since
    the snapshot, and return one (app_id, ref, rebuild, image) per app worth re-deploying:
    auto_deploy on, the orphan younger than build_timeout, and no later deploy
    for the app that was not itself swept."""
    now = dt.datetime.now(dt.timezone.utc)
    resume: dict[int, tuple[int, str, bool, str]] = {}
    with db.session() as s:
        rows = (s.query(Deploy).filter(Deploy.id.in_(list(snapshot)),
                                       Deploy.status.in_(ACTIVE_STATUSES))
                .order_by(Deploy.id).all())
        rows = [d for d in rows if len(d.log or "") == snapshot[d.id]]
        orphan_ids = {d.id for d in rows}
        for d in rows:
            d.log = (d.log or "") + f"\n[koyra] FAILED: {ORPHAN_REASON}\n"
            d.status = "failed"
            d.finished_at = now
        s.flush()
        for d in rows:
            app = s.get(App, d.app_id)
            if app is None or not app.auto_deploy:
                continue
            if (now - _aware(d.created_at)).total_seconds() > build_timeout:
                continue
            later = (s.query(Deploy)
                     .filter(Deploy.app_id == d.app_id, Deploy.id > d.id,
                             ~Deploy.id.in_(orphan_ids)).first())
            if later is None:
                resume[d.app_id] = (d.app_id, d.ref, d.rebuild, d.image)
        s.commit()
    return list(resume.values())


@dataclass
class Deployer:
    settings: Settings
    docker: DockerControl
    crypto: CryptoBox
    cloner: Callable[[str, str, str, Path], str] = git_clone
    # Provisions per-app Redis ACL users when a manifest sets `redis: true`.
    # None → built lazily from settings (a RedisClientAdmin) on first need.
    redis_admin: "redisbus.RedisAdmin | None" = None
    # on_event(app_id, event, detail, host) — fired on deploy_live / deploy_failed.
    on_event: Callable[[int, str, str, str], None] | None = None
    alerts: AlertStats = field(default_factory=AlertStats)
    _locks: dict = field(default_factory=dict)
    _locks_guard: threading.Lock = field(default_factory=threading.Lock)

    def _lock_for(self, app_id: int) -> threading.Lock:
        with self._locks_guard:
            lk = self._locks.get(app_id)
            if lk is None:
                lk = threading.Lock()
                self._locks[app_id] = lk
            return lk

    def run_deploy(self, db: Database, deploy_id: int) -> None:
        """Serialize deploys per app so concurrent deploys can't race the shared
        volume; different apps still deploy in parallel."""
        with db.session() as s:
            d = s.get(Deploy, deploy_id)
            if d is None:
                return
            app_id = d.app_id
        with self._lock_for(app_id):
            self._run_deploy(db, deploy_id)

    @contextlib.contextmanager
    def exclusive(self, app_id: int) -> Iterator[bool]:
        """Keep deploys of this app from starting. False if one is running now."""
        lock = self._lock_for(app_id)
        free = lock.acquire(blocking=False)
        try:
            yield free
        finally:
            if free:
                lock.release()

    def _fire(self, app_id: int, event: str, detail: str, host: str) -> None:
        if self.on_event:
            try:
                self.on_event(app_id, event, detail, host)
            except Exception:  # noqa: BLE001
                pass

    def _hide_known(self, db: Database, app_id: int, **what: bool) -> Callable[[str], str]:
        """A redactor for this app (``what``: see ``redact.for_app``). If the
        values to hide cannot be read, it hides the whole text."""
        try:
            with db.session() as s:
                return redact.for_app(s, s.get(App, app_id), self.crypto, self.settings, **what)
        except Exception as e:  # noqa: BLE001 - never let this break the failure path
            print(f"[koyra] cannot redact: {type(e).__name__}", file=sys.stderr)
            return lambda _: "(hidden: could not check it for secret values)"

    def _post_failure_webhook(self, db: Database, deploy_id: int, url: str,
                              app_name: str, error: str) -> str:
        """Best-effort machine-readable failure notification (issue #61): POST
        the failure + log tail to the manifest's ``notify.on_failure`` URL. This
        is the structured sibling of the email alert (notifier, fired via
        on_event) — an automation/webhook target, not a human inbox. Strictly
        best-effort: no error (bad URL, timeout, DB hiccup) can break the
        deploy-failure path. Returns the outcome for the deploy log. That names
        the host only: a chat webhook's path is its password."""
        host = "the webhook"
        try:
            host = httpx.URL(url).host
            status = self._send_failure_webhook(db, deploy_id, url, app_name, error)
            error = "" if status < 300 else f"HTTP {status}"
        except Exception as e:  # noqa: BLE001 - never let a webhook break the deploy
            error = type(e).__name__
        self.alerts.record("webhook", error)
        if error:
            print(f"[koyra] notify.on_failure to {host} failed: {error}", file=sys.stderr)
            # No reason here: it would tell an app's people which hosts and ports
            # the control plane can reach.
            return (f"[koyra] notify.on_failure was NOT delivered to {host}. "
                    "The control plane's log says why")
        return f"[koyra] notify.on_failure delivered to {host}"

    def _send_failure_webhook(self, db: Database, deploy_id: int, url: str,
                              app_name: str, error: str) -> int:
        with db.session() as s:
            d = s.get(Deploy, deploy_id)
            log, app_id = d.log or "", d.app_id
        log = self._hide_known(db, app_id)(log)   # before the cut
        tail = "\n".join(log.splitlines()[-50:])
        return httpx.post(url, json={"app": app_name, "deploy_id": deploy_id,
                                     "status": "failed", "error": error,
                                     "log_tail": tail}, timeout=10).status_code

    def _get_redis_admin(self) -> "redisbus.RedisAdmin":
        if self.redis_admin is None:
            self.redis_admin = redisbus.RedisClientAdmin(
                self.settings.redis_host, self.settings.redis_port,
                self.settings.redis_admin_password)
        return self.redis_admin

    def _sync_cron_jobs(self, db: Database, app_id: int, manifest: Manifest) -> None:
        """Mirror the manifest's cron jobs into the DB so the scheduler can read
        them without re-cloning: upsert by (app_id, name), delete dropped ones,
        and refresh schedule/command in place (preserving last_run_at + history)."""
        wanted = {c.name: c for c in manifest.cron}
        with db.session() as s:
            existing = {j.name: j for j in
                        s.query(CronJob).filter_by(app_id=app_id).all()}
            for name, job in existing.items():
                if name not in wanted:
                    s.delete(job)
            for name, spec in wanted.items():
                job = existing.get(name)
                if job is None:
                    s.add(CronJob(app_id=app_id, name=name,
                                  schedule=spec.schedule, command=spec.command))
                else:
                    job.schedule, job.command = spec.schedule, spec.command
            s.commit()

    def _service_node(self, app_name: str) -> str:
        """Hostname of the node the app's web task is placed on, or '' if the
        service isn't scheduled yet. Best-effort — any docker error returns ''."""
        try:
            st = self.docker.service_status(f"koyra-{app_name}_{app_name}")
        except Exception:  # noqa: BLE001
            return ""
        for t in st.get("tasks", []):
            if t.get("node"):
                return t["node"]
        return ""

    @staticmethod
    def _running_new(st: dict, image: str) -> int:
        """Running tasks of THIS deploy's image. During a start-first update the
        old task keeps serving (and counting as Running) until the new one is
        healthy, and after an automatic rollback only old-image tasks remain —
        so plain replica counting lies; image identity is what distinguishes
        \"new task live\" from \"previous deployment still serving\". A task
        with no image field (test fakes) counts as new."""
        n = 0
        for t in st.get("tasks", []):
            img = t.get("image", "")
            if t.get("state", "").startswith("Running") and (
                    not img or img == image or img.startswith(image + "@")):
                n += 1
        return n

    def _wait_converged(self, emit: Callable[[str], None],
                        app_name: str, manifest: Manifest, image: str) -> None:
        """Block until every service in the app's stack converges — all desired
        replicas Running ON THIS DEPLOY'S IMAGE (with a healthcheck, swarm only
        reports Running once the container is healthy) — or raise with the real
        task error from `service ps --no-trunc`.

        `docker stack deploy` returns as soon as tasks are *created*; whether
        they ever start is a separate question, and answering it here is what
        keeps the deploy status truthful. Failure modes:
        - swarm rolled back / paused THIS update (guarded on having seen it
          start, since UpdateStatus persists from previous deploys) → the
          previous deployment is still serving; fail immediately and say so.
        - no task left with desired-state Running but errors recorded → swarm
          exhausted the restart policy; fail immediately with the task error.
        - anything else (restart-looping, stuck Starting, never scheduled) →
          fail at the timeout, surfacing the last task error seen.
        """
        services = [f"koyra-{app_name}_{app_name}"] + [
            f"koyra-{app_name}_{worker_service_name(app_name, w.name)}"
            for w in manifest.workers]
        # Copies are replaced one at a time (parallelism 1, start-first), each
        # allowed the full start period, so the wait grows with the copy count.
        copies = max([manifest.replicas] + [w.replicas for w in manifest.workers])
        deadline = time.monotonic() + self.settings.deploy_converge_timeout * copies
        last_err: dict[str, str] = {}
        emitted: set[str] = set()
        saw_updating: set[str] = set()
        pending = services

        def status(svc: str) -> dict:
            """Nothing while docker does not answer: keep waiting, up to the deadline."""
            try:
                return self.docker.service_status(svc)
            except DockerUnavailable as e:
                if str(e) not in emitted:
                    emitted.add(str(e))
                    emit(f"[koyra] {e}; still waiting")
                return {"unknown": str(e)}

        while True:
            still = []
            for svc in pending:
                st = status(svc)
                errs = st.get("errors") or [
                    t["error"] for t in st.get("tasks", []) if t.get("error")]
                if errs:
                    last_err[svc] = errs[0]
                    if errs[0] not in emitted:  # surface while still retrying
                        emitted.add(errs[0])
                        emit(f"[koyra] {svc} task error: {errs[0]}")
                update = st.get("update_state", "")
                if update == "updating":
                    saw_updating.add(svc)
                elif svc in saw_updating and (
                        update == "paused" or update.startswith("rollback")):
                    raise RuntimeError(
                        f"swarm rolled back the update to {svc} — the previous "
                        f"deployment is still running and serving traffic. "
                        f"Task error: {last_err.get(svc) or 'unknown'}")
                desired = st.get("desired", 0)
                if st.get("exists") and desired > 0 \
                        and self._running_new(st, image) >= desired:
                    emit(f"[koyra] {svc} converged ({desired}/{desired} running)")
                    continue
                if st.get("exists") and not st.get("tasks") and last_err.get(svc):
                    # No task is even trying anymore: restart attempts exhausted.
                    raise RuntimeError(
                        f"{svc} failed to start (swarm gave up retrying): "
                        f"{last_err[svc]}")
                still.append(svc)
            if not still:
                return
            if time.monotonic() >= deadline:
                svc = still[0]
                st = status(svc)
                if st.get("unknown"):
                    raise RuntimeError(
                        f"cannot tell whether {svc} started: {st['unknown']}. It may be running")
                detail = last_err.get(svc) or (
                    "no task error reported — check the service logs (task "
                    f"state: {(st.get('tasks') or [{}])[0].get('state', 'not scheduled')})")
                old_serving = st.get("running", 0) > self._running_new(st, image)
                raise RuntimeError(
                    f"{svc} did not converge within "
                    f"{self.settings.deploy_converge_timeout}s "
                    f"({self._running_new(st, image)}/{st.get('desired', 0)} on the new "
                    f"image{'; the previous deployment is still serving traffic' if old_serving else ''}): "
                    f"{detail}")
            time.sleep(self.settings.deploy_converge_poll)
            pending = still

    def _place_local(self, app_name: str, key: str, manifest: Manifest, pinned: bool,
                     pin_node: str,
                     home: str, held: list[str]) -> str:
        """The node that holds, or will hold, the app's persist_local directories
        ("" without any). Raises, before the build, for a deploy that would start
        without its data. ``held`` is what node ``home`` already holds."""
        nfs = Path(self.settings.nfs_base) / app_name

        def has_files(d: str) -> bool:
            return (nfs / d).is_dir() and any((nfs / d).iterdir())

        def copy(d: str, back: bool = False) -> str:
            # Mounted by address: `-v name:` would make an empty volume, without a word,
            # on a node that does not have the NFS one yet.
            old = (f"""'type=volume,dst={{}},volume-opt=type=nfs,volume-opt=device=:{nfs / d},"""
                   f""""volume-opt=o=addr={self.settings.nfs_server},rw,nfsvers=4"'"""
                   if self.settings.nfs_server else f"type=bind,src={nfs / d},dst={{}}")
            new = f"type=volume,src=koyra-{app_name}_{local_volume(key, d)},dst={{}}"
            src, dst = (new, old) if back else (old, new)
            # The mark is made last, so half a copy never passes for a whole one.
            mark = f"touch /to/{ON_NFS}" if back else f"rm -f /to/{ON_NFS}"
            return (f"docker run --rm --mount {src.format('/from')} --mount {dst.format('/to')} "
                    "alpine sh -c 'if [ -n \"$(ls -A /to)\" ]; then echo NOT COPIED: the target has "
                    f"files; exit 1; fi; cp -a /from/. /to/ && {mark} && echo COPIED'")

        # An older commit, or a removed key, must not start the app without its files.
        for d in held:
            if d in manifest.persist_local:
                continue
            if d not in map(top_dir, manifest.persist):
                raise RuntimeError(
                    f"the app's {d} directory is on the disk of node {home}, but the manifest lists "
                    f"it in neither persist_local nor persist, so the app would start without it. "
                    f"Add {d} to persist_local. To stop keeping it, move it back to persist first.")
            if not (nfs / d / ON_NFS).exists():
                (nfs / d).mkdir(parents=True, exist_ok=True)
                raise RuntimeError(
                    f"persist: {d} would start without its files, which are on the disk of node "
                    f"{home}. Stop the app, empty {nfs / d}, run this on {home}, and deploy again "
                    f"when it says COPIED: {copy(d, back=True)}")
        if not manifest.persist_local:
            return ""
        dirs = ", ".join(manifest.persist_local)
        if manifest.replicas > 1:
            raise RuntimeError(f"replicas: {manifest.replicas} with persist_local: {dirs}. "
                               "Data on one node's disk allows one copy only. Set replicas: 1.")
        if not pinned and not self.settings.app_node:
            raise RuntimeError(
                f"persist_local: {dirs} is kept on one node's disk, so the app must stay on "
                "that node. Turn on \"Pin to node\" in the app's Settings, then deploy again.")
        node = (pin_node or home or self._service_node(app_name)) if pinned else self.settings.app_node
        if not node:
            raise RuntimeError(
                f"persist_local: {dirs} needs a node, and this app has none yet. Deploy it once "
                "without persist_local and with \"Pin to node\" on, then add persist_local.")
        if home and node != home:
            raise RuntimeError(
                f"persist_local: {', '.join(held)} is on the disk of node {home}, but this deploy "
                f"would run on {node}. To stay on {home}, turn \"Pin to node\" off, save, turn it "
                "on, save, and deploy again.")
        for d in manifest.persist_local:
            if has_files(d):
                raise RuntimeError(
                    f"persist_local: {d} would start empty, because its files are still in "
                    f"{nfs / d}. Stop the app and run the command below on {node}. When it says "
                    "COPIED, rename that folder and deploy again. If it says NOT COPIED, the node "
                    "has files from an earlier move: remove that volume with docker volume rm "
                    f"koyra-{app_name}_{local_volume(key, d)}, and run it again. {copy(d)}")
        return node

    def _save_local_data(self, db: Database, app_id: int, node: str, dirs: list[str]) -> None:
        """Record which persist_local directories the app has, and where."""
        with db.session() as s:
            s.query(AppLocalData).filter_by(app_id=app_id).delete()
            if dirs:
                s.add(AppLocalData(app_id=app_id, node=node, dirs=json.dumps(dirs)))
            s.commit()

    def _save_pin_node(self, db: Database, app_id: int, node: str) -> None:
        """Record the node a pinned app landed on (no-op if it got unpinned)."""
        with db.session() as s:
            pin = s.get(AppPin, app_id)
            if pin is not None:
                pin.node = node
                s.commit()

    def _run_deploy(self, db: Database, deploy_id: int) -> None:
        """Execute a deploy end-to-end, updating the Deploy row as it goes."""
        with db.session() as s:
            deploy = s.get(Deploy, deploy_id)
            if deploy is None:
                return
            app = deploy.app
            app_id = app.id
            app_name, repo_url, ref = app.name, app.repo_url, deploy.ref
            rebuild, old_image = deploy.rebuild, deploy.image
            if old_image == LIVE_IMAGE:
                old_image = s.query(Deploy.image).filter_by(app_id=app_id, status="live").order_by(
                    Deploy.id.desc()).limit(1).scalar() or ""
            env_overrides = {e.key: e.value for e in app.env_vars}
            manifest_path = env_overrides.pop(MANIFEST_ENV, None)
            secrets_error = ""      # raised below, where it fails the deploy
            try:
                secret_values = {sec.key: self.crypto.decrypt(sec.value_encrypted)
                                 for sec in app.secrets}
            except Exception as e:  # noqa: BLE001
                secret_values = {}
                secrets_error = (f"could not decrypt the app's secrets ({type(e).__name__}). "
                                 "Was KOYRA_SECRET_KEY changed?")
            git_token = secret_values.pop(GIT_TOKEN_SECRET, "")
            manifest_secret = secret_values.pop(MANIFEST_ENV, None) is not None
            owner_login = app.owner_login
            # Primary host first, so it's the canonical one in the router rule.
            hosts = [d.host for d in sorted(
                app.domains, key=lambda d: (not d.is_primary, d.id))]
            an = app.analytics
            if an is None:  # backfill for apps created before analytics existed
                an = AppAnalytics(app_id=app.id, token=secrets.token_urlsafe(12), enabled=True)
                s.add(an)
                s.commit()
            analytics_site = an.token if an.enabled else ""
            pinned = app.pin is not None
            volume_key = app.subdomain_token
            local = s.get(AppLocalData, app_id)
            home, held = (local.node, json.loads(local.dirs)) if local else ("", [])
            pin_node = app.pin.node if app.pin else ""

        def execute(*statements: tuple[str, dict]) -> None:
            with db.session() as s:
                for sql, values in statements:
                    s.execute(text(sql), values)
                s.commit()

        def remember_image(tag: str) -> None:
            with db.session() as s:
                s.add(BuiltImage(app_id=app_id, tag=tag))
                s.commit()

        dlog = _DeployLog(db, deploy_id)
        emit = dlog.emit

        dest: Path | None = None
        manifest: Manifest | None = None
        build_log_lines: list[str] = []
        owner_token = ""
        try:
            emit(f"[koyra] deploy #{deploy_id} for {app_name} @ {ref}", "building")
            if secrets_error:
                raise RuntimeError(secrets_error)
            # Refuse rather than quietly deploy .paas/app.yaml: an app that set
            # KOYRA_MANIFEST meant to opt out of something in it.
            if manifest_secret:
                raise ValueError(f"{MANIFEST_ENV} is set as a secret; set it as an env var")
            if manifest_path is not None:
                manifest_path = manifest_path.strip()
                if not manifest_path:
                    raise ValueError(f"{MANIFEST_ENV} is blank; set a path or remove it")
            # Clone to LOCAL disk (build_dir), never NFS: the build runs here and
            # its result goes into an image, so NFS small-file I/O never touches a
            # build (that's what made npm ci glacial and stalled the control plane).
            dest = Path(self.settings.build_dir) / f"{app_name}-{deploy_id}"
            # Clone credentials, most specific first: the app's own
            # KOYRA_GIT_TOKEN wins outright; otherwise the owner's GitHub App
            # token (repos they installed the App on), then the platform PAT.
            if not git_token:
                owner_token = github.user_token(db, self.crypto, self.settings, owner_login)
            tokens = ([git_token] if git_token
                      else [t for t in (owner_token, self.settings.github_pat) if t] or [""])
            for i, tok in enumerate(tokens):
                try:
                    commit = self.cloner(repo_url, ref, tok, dest)
                    break
                except RuntimeError:
                    if i == len(tokens) - 1:
                        raise
                    emit("[koyra] clone with your GitHub token failed; "
                         "retrying with the platform token")
                    shutil.rmtree(dest, ignore_errors=True)
            _retry(lambda: execute(
                ('UPDATE deploys SET "commit" = :c WHERE id = :i', {"c": commit, "i": deploy_id})))
            emit(f"[koyra] checked out {commit[:12]}")

            manifest, synthesized = resolve_manifest(dest, app_name, manifest_path or "")
            if synthesized:
                emit("[koyra] no manifest found; repo looks static → runtime: static")
            emit(f"[koyra] manifest ok: {manifest.name} (runtime={manifest.runtime})"
                 + (f" from {manifest_path}" if manifest_path else ""))
            for line in unknown_keys(manifest):
                emit(f"[koyra] Warning: manifest: {line}. The next release of koyracloud refuses it")
            # Only a warning: the app may have a default, or need it for one feature.
            provided = {*secret_values, *env_overrides, *manifest.env, *(("REDIS_URL",) if manifest.redis else ())}
            if missing := [name for name in manifest.secrets if name not in provided]:
                emit("[koyra] Warning: the manifest lists secrets that have no value: "
                     f"{', '.join(missing)}. The app starts without them. Set them on the Secrets tab.")
            if public := sorted(k for k in secret_values if PUBLIC_NAME.match(k)):
                emit(f"[koyra] Warning: {', '.join(public)}: the name says that the build puts this "
                     "value in the page, but a secret is only there at run time, so the page gets "
                     "nothing. Set it as an env var. Everyone can read it in the page.")
            # A pinned app is pinned because it keeps state on its node. More
            # than one copy would spread over nodes on its first deploy, then
            # all move to whichever node got recorded: refuse it before
            # spending a build on it.
            if manifest.replicas > 1 and pinned:
                raise RuntimeError(
                    f"replicas: {manifest.replicas} on a pinned app — a pinned app "
                    "keeps its data on one node and runs one copy. Set replicas: 1, "
                    "or unpin the app.")
            if local_node := self._place_local(app_name, volume_key, manifest, pinned, pin_node,
                                               home, held):
                if pinned and not pin_node:
                    _retry(lambda: self._save_pin_node(db, app_id, local_node))
                pin_node = local_node

            # Build context: the repo root, or a subdirectory for monorepo apps
            # (manifest.root). The Dockerfile path and any generated Dockerfile are
            # relative to this context. Resolve symlinks and assert the context
            # stays inside the clone, so a crafted manifest + an in-repo symlink
            # can't point the build context (and COPY) at the host filesystem.
            dest_real = dest.resolve()
            if manifest.root:
                build_ctx = (dest / manifest.root).resolve()
                if not build_ctx.is_dir():
                    raise FileNotFoundError(
                        f"manifest root '{manifest.root}' is not a directory in the repo")
                if build_ctx != dest_real and not str(build_ctx).startswith(str(dest_real) + os.sep):
                    raise ValueError(f"manifest root '{manifest.root}' escapes the repo")
                emit(f"[koyra] build context: {manifest.root}/")
            else:
                build_ctx = dest_real

            # Build a per-app image: either the repo's OWN Dockerfile, or one we
            # generate from the manifest. Build-time-inlined vars (NEXT_PUBLIC_*/
            # VITE_*) go in as build-args; secrets stay runtime-only (not baked).
            # Resolved before the render because a generated Dockerfile has to
            # DECLARE each arg for the build steps to see it.
            build_args = {**manifest.env, **env_overrides}
            # Out of the hash too, or a change would rebuild and still have no effect.
            # A repo's own Dockerfile may declare names that a generated one cannot.
            valid = re.compile(r"[^\s=]+") if manifest.uses_dockerfile else ARG_NAME
            if bad := sorted(k for k in build_args if not valid.fullmatch(k)):
                emit("[koyra] Warning: not passed to the build, because the name is not valid: "
                     + ", ".join(repr(k) for k in bad))
                build_args = {k: v for k, v in build_args.items() if k not in bad}
            if manifest.uses_dockerfile:
                dockerfile = manifest.dockerfile or "Dockerfile"
                dockerfile_path = build_ctx / dockerfile
                if not dockerfile_path.is_file():
                    raise FileNotFoundError(
                        f"manifest references {dockerfile} but it's not in the build context")
                emit(f"[koyra] building image from {dockerfile}", "building")
                # Best-effort: a healthcheck against a python3-less alpine final
                # stage never fails the build/deploy, so this must fire on the
                # happy path, not just in the except block below (unlike
                # detect_log_hints) — swarm kills the container 30-60s later.
                try:
                    dockerfile_text = dockerfile_path.read_text(errors="replace")
                except OSError:
                    dockerfile_text = ""
                hint = detect_healthcheck_hint(manifest, dockerfile_text)
                if hint:
                    emit(f"[koyra] Hint: {hint}")
            else:
                dockerfile = ".koyra.Dockerfile"
                (build_ctx / dockerfile).write_text(
                    render_dockerfile(manifest, self.settings.runtime_image, build_args))
                dockerfile_text = ""
                emit("[koyra] building image (generated Dockerfile)", "building")
            if warning := missing_healthcheck_hint(manifest, dockerfile_text):
                emit(f"[koyra] Warning: {warning}")

            base = f"{self.settings.registry}/koyra-app-{app_name}"
            # The image identity is the commit AND a hash of the build-args
            # (NEXT_PUBLIC_*/VITE_* etc. inlined at build time). Tagging by
            # commit alone meant an env-only change silently reused the stale
            # image; folding the build-args into the tag forces a rebuild when
            # any of them change, while an unchanged redeploy (e.g. re-rendering
            # routing after a domain change) still maps to the same tag.
            args_hash = hashlib.sha256(
                json.dumps(build_args, sort_keys=True, separators=(",", ":")).encode()
            ).hexdigest()[:12]
            image = f"{base}:{commit[:12]}-{args_hash}"
            wanted = same_code = image
            # The base image is a build input too: without it, a security update of
            # the runtime image reaches no app until its next commit (#94).
            on_runtime = not manifest.uses_dockerfile and manifest.runtime != "go"
            if on_runtime:
                base_id, problem = self.docker.image_id(self.settings.runtime_image)
                if problem:
                    print(f"[koyra] cannot pull {self.settings.runtime_image}: {problem}", file=sys.stderr)
                    emit("[koyra] Warning: could not check for a newer base image; "
                         "using the one on this node")
                if base_id:
                    image += f"-{base_id.removeprefix('sha256:')[:12]}"
                # "Redeploy" of an old deploy must bring back what ran then, and fast.
                if ref != commit:
                    wanted = image
            # Skip the build only when an image with these inputs was already built
            # + pushed by a prior deploy: it's in the registry, so the redeploy is a
            # pure swarm service deploy. First choice is the image that this deploy
            # asks for, whatever its base image, then the last one that went live (so a forced rebuild
            # stays and a broken one does not), then the last one built.
            def fits(tag):  # noqa: ANN001, ANN202 - a column
                return (tag == wanted) | tag.startswith(f"{wanted}-", autoescape=True)
            with db.session() as s:
                last_live = s.query(Deploy.image).filter(
                    Deploy.app_id == app_id, Deploy.status.in_(("live", "superseded")),
                    fits(Deploy.image)).order_by(Deploy.id.desc()).limit(1).scalar()
                last_built = s.query(BuiltImage.tag).filter(
                    BuiltImage.app_id == app_id, fits(BuiltImage.tag),
                ).order_by(BuiltImage.id.desc()).limit(1).scalar()
            # Another commit or other build values: that image does not fit any more.
            if not (old_image == same_code or old_image.startswith(f"{same_code}-")):
                old_image = ""
            built = old_image or last_live or last_built
            flags: tuple[str, ...] = ()
            if rebuild:
                # A new tag, or swarm and the wait below would not see a change.
                image += f"-r{deploy_id}"
                # The runtime image was pulled above, and may exist on this node only.
                flags = ("--no-cache",) if on_runtime else ("--no-cache", "--pull")
                emit("[koyra] rebuild: no cache, newest base image")
            if built and not rebuild:
                image = built
                emit(f"[koyra] {commit[:12]} (build {args_hash}) already in the "
                     "registry → reusing the image (no rebuild)")
            else:
                try:
                    for line in self.docker.image_build(image, str(build_ctx), build_args,
                                                        str(build_ctx / dockerfile), flags):
                        build_log_lines.append(line)
                        emit(line)
                except Exception:
                    # For the "devDependencies skipped" hint: docker's own output
                    # does not show the value.
                    if build_args.get("NODE_ENV") == "production":
                        build_log_lines.append("NODE_ENV=production")
                    raise
                self.docker.image_tag(image, f"{base}:latest")
                emit(f"[koyra] pushing {image} → registry", "building")
                for line in self.docker.image_push(image):
                    build_log_lines.append(line)
                    emit(line)
                for line in self.docker.image_push(f"{base}:latest"):
                    build_log_lines.append(line)
                    emit(line)
                _retry(lambda: remember_image(image))

            # Ensure each persist dir exists on the NFS so its volume's device
            # path resolves (the control plane has the NFS base mounted).
            for d in manifest.persist:
                (Path(self.settings.nfs_base) / app_name / d).mkdir(
                    parents=True, exist_ok=True)

            # Provision the shared-Redis ACL user (stable URL across redeploys)
            # when the manifest opts in; fail loudly if the instance has no Redis.
            redis_url = ""
            if manifest.redis:
                emit("[koyra] provisioning Redis (shared bus, scoped ACL user)")
                redis_url = redisbus.provision(
                    db, self.crypto, self.settings, self._get_redis_admin(),
                    app_id, app_name)
                emit(f"[koyra] Redis ready — REDIS_URL injected "
                     f"(namespace keys/channels as `{app_name}:`)")

            # Mirror manifest cron jobs into the DB for the scheduler.
            _retry(lambda: self._sync_cron_jobs(db, app_id, manifest))
            if manifest.cron:
                emit(f"[koyra] {len(manifest.cron)} cron job(s) scheduled (UTC)")
            if manifest.workers:
                emit(f"[koyra] {len(manifest.workers)} worker(s) in this stack")

            # Pinned but node not yet recorded: if the app is already running
            # (a redeploy), learn its current node now so this deploy pins it;
            # a brand-new app has no task yet and gets pinned after it converges.
            if pinned and not pin_node:
                pin_node = self._service_node(app_name)
                if pin_node:
                    _retry(lambda: self._save_pin_node(db, app_id, pin_node))
                    emit(f"[koyra] pinned to node {pin_node}")

            stack = render_stack(
                manifest,
                app_name=app_name,
                image=image,
                env_overrides=env_overrides,
                secret_values=secret_values,
                settings=self.settings,
                hosts=hosts or None,
                analytics_site=analytics_site,
                redis_url=redis_url,
                pin_node=pin_node,
                volume_key=volume_key,
            )
            if manifest.replicas > 1 and self.settings.app_node:
                emit(f"[koyra] warning: every app on this instance is placed on node "
                     f"{self.settings.app_node}, so all {manifest.replicas} copies run "
                     "there; they survive a crashed copy, not a lost node")
            if manifest.replicas > 1 and manifest.persist and not self.settings.nfs_server:
                emit("[koyra] warning: no NFS server is set, so each copy keeps its own "
                     f"local {', '.join(manifest.persist)}; copies on different nodes "
                     "will not see the same files")
            if manifest.persist_local:   # before it can write there
                _retry(lambda: self._save_local_data(
                    db, app_id, pin_node, sorted({*held, *manifest.persist_local})))
            emit("[koyra] image ready; deploying service to swarm", "deploying")
            for line in self.docker.deploy(f"koyra-{app_name}", stack):
                emit(line)
            # `stack deploy` only CREATES tasks — success means nothing until
            # the service actually converges (task Running + healthy). Wait for
            # it; on failure this raises with the real task error and the
            # except path below marks the deploy failed.
            emit("[koyra] stack deployed; waiting for the service to converge")
            dlog.flush()   # the wait may emit nothing for minutes — show this now
            self._wait_converged(emit, app_name, manifest, image)
            # Only now: had swarm rolled back, the old tasks would still use the rest.
            if held and set(held) - set(manifest.persist_local):
                _retry(lambda: self._save_local_data(
                    db, app_id, pin_node or home, manifest.persist_local))
            # Only the newest live deploy actually serves traffic — each deploy
            # replaces the running container — so demote any prior live row for
            # this app in the same transaction that marks this one live.
            dlog.flush()   # buffered lines must land before "deploy complete"
            dlog.status = None      # an older status must not replace "live"
            _retry(lambda: execute(
                ("UPDATE deploys SET status = 'superseded' "
                 "WHERE app_id = :a AND status = 'live' AND id != :i",
                 {"a": app_id, "i": deploy_id}),
                ("UPDATE deploys SET log = COALESCE(log, '') || :l, "
                 "status = 'live', image = :g WHERE id = :i",
                 {"l": "[koyra] deploy complete — live\n", "g": image, "i": deploy_id})))
            # Brand-new pinned app: record the node swarm just placed it on, so
            # future deploys carry the constraint. Swarm assigns the node at
            # schedule time (before the container is up), but `service ps` can lag
            # the deploy by a beat — retry briefly, else learn on the next deploy.
            if pinned and not pin_node:
                for _ in range(5):
                    pin_node = self._service_node(app_name)
                    if pin_node:
                        break
                    time.sleep(1.0)
                if pin_node:
                    _retry(lambda: self._save_pin_node(db, app_id, pin_node))
                    emit(f"[koyra] pinned to node {pin_node} (recorded for future deploys)")
            self._fire(app_id, "deploy_live", "", hosts[0] if hosts else "")
        except Exception as exc:  # noqa: BLE001 — surface a scrubbed error
            msg = str(exc)
            for tok in (self.settings.github_pat, git_token, owner_token):
                if tok:
                    msg = msg.replace(tok, "***")
            # The app's own log keeps plain env values, which its people can read
            # anyway. The email and the webhook leave the platform, so there they go.
            for_log = self._hide_known(db, app_id, env=False, url_logins=False)
            raw, msg = msg, self._hide_known(db, app_id)(msg)
            emit(f"[koyra] FAILED: {for_log(raw)}", "failed")
            for hint in detect_log_hints([*build_log_lines, raw]):
                emit(f"[koyra] Hint: {hint}")
            # Full traceback goes to the server's stderr only, never the UI log.
            print(f"{type(exc).__name__}:", for_log(traceback.format_exc()), file=sys.stderr)
            self._fire(app_id, "deploy_failed", msg, hosts[0] if hosts else "")
            # Machine-readable failure webhook (issue #61). Only reachable once
            # the manifest parsed — a failure before that (e.g. a clone error)
            # can't know the URL. Flush first so the log tail we POST includes
            # the FAILED line + hints just emitted.
            if manifest is not None and manifest.notify and manifest.notify.on_failure:
                dlog.flush()
                emit(self._post_failure_webhook(
                    db, deploy_id, manifest.notify.on_failure, app_name, msg))
        finally:
            dlog.flush(last=True)   # tail of the log (e.g. failure hints past the last status)
            if dest is not None:
                shutil.rmtree(dest, ignore_errors=True)   # free the local build dir
            _retry(lambda: execute(
                ("UPDATE deploys SET finished_at = :t WHERE id = :i",
                 {"t": dt.datetime.now(dt.timezone.utc), "i": deploy_id})))
