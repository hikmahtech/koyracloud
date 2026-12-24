"""Cron scheduler: launches each app's manifest cron jobs on their schedule as
Swarm run-to-completion jobs from the app's current live image.

``due_jobs`` is pure w.r.t. time (``now`` injected) so it's unit-tested;
``launch`` runs one job over the injected ``DockerControl`` and records a
``CronRun``; ``CronScheduler.run`` is the background loop (modeled on
``monitor.UptimeMonitor``). Schedules are UTC. No catch-up: a job overdue after
downtime fires once, not once per missed slot.
"""
from __future__ import annotations

import datetime as dt
import threading
from typing import Callable

from croniter import croniter

from koyracloud import redisbus
from koyracloud.config import Settings
from koyracloud.crypto import CryptoBox
from koyracloud.db import Database
from koyracloud.deployer import GIT_TOKEN_SECRET, MANIFEST_ENV
from koyracloud.docker_ctl import DockerControl, newest_part
from koyracloud.models import App, AppRedis, BuiltImage, CronJob, CronRun, Deploy

LOG_CHARS = 10_000          # the newest part of a run's log that is stored


def _utcnow() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def _as_utc(d: dt.datetime) -> dt.datetime:
    """SQLite returns naive datetimes; treat naive as UTC so cron math + the
    ``<= now`` comparison stay timezone-consistent."""
    return d.replace(tzinfo=dt.timezone.utc) if d.tzinfo is None else d.astimezone(dt.timezone.utc)


def next_run(job: CronJob) -> dt.datetime | None:
    """When the scheduler will next launch ``job`` (UTC), by the rule
    ``due_jobs`` uses: the first fire after its last run, or after its creation
    if it never ran. A time in the past means "at the next tick". None for a
    disabled job or a schedule croniter rejects."""
    if not job.enabled:
        return None
    try:
        return _as_utc(croniter(job.schedule, _as_utc(job.last_run_at or job.created_at))
                       .get_next(dt.datetime))
    except Exception:  # noqa: BLE001 - same as due_jobs, a bad schedule never fires
        return None


def due_jobs(db: Database, now: dt.datetime | None = None) -> list[int]:
    """IDs of enabled cron jobs whose next fire (after the last run, or creation
    if never run) is at/before ``now`` — excluding jobs whose previous run is
    still in flight (skip-if-running overlap policy)."""
    now = now or _utcnow()
    out: list[int] = []
    with db.session() as s:
        for job in s.query(CronJob).filter_by(enabled=True).all():
            still_running = s.query(CronRun.id).filter_by(
                cron_job_id=job.id, status="running").first()
            if still_running:
                continue
            base = _as_utc(job.last_run_at or job.created_at)
            try:
                nxt = croniter(job.schedule, base).get_next(dt.datetime)
            except Exception:  # noqa: BLE001 — a malformed schedule never fires
                continue
            if _as_utc(nxt) <= now:
                out.append(job.id)
    return out


def _job_container(cron_job_id: int, run_id: int) -> str:
    return f"koyra-cron-{cron_job_id}-{run_id}"


# on_event(app_id, event, detail, topic). False: there is nowhere to send it.
OnEvent = Callable[[int, str, str, str], "bool | None"]
_report_lock = threading.Lock()


def report_change(db: Database, cron_job_id: int, on_event: OnEvent | None) -> None:
    """Tell ``on_event`` when a job starts to fail and when it works again. Only
    the change: a job that runs each minute must not send an email each minute.

    What was last said is stored on the job. Comparing with the run before would
    go wrong when runs overlap, and would never make up for a missed alert. The
    mark is set after the alert has started, so an alert that cannot start goes
    out with the next run. One at a time, so two runs that end together agree
    (there is one control plane)."""
    if on_event is None:
        return
    try:
        with _report_lock, db.session() as s:
            job = s.get(CronJob, cron_job_id)
            run = (s.query(CronRun).filter(CronRun.cron_job_id == cron_job_id,
                                           CronRun.status.in_(("success", "failed")))
                   .order_by(CronRun.id.desc()).first())
            if job is None or run is None or (run.status == "failed") == job.alerted:
                return
            failed = run.status == "failed"
            why = f" (exit code {run.exit_code})" if run.exit_code is not None else " (did not finish)"
            sent = on_event(job.app_id, "cron_failed" if failed else "cron_recovered",
                            job.name + (why if failed else ""), f"cron:{job.name}")
            if sent is not False:
                job.alerted = failed
                s.commit()
    except Exception as e:  # noqa: BLE001 - the run is recorded; the next one reports
        print(f"[koyra:cron] job {cron_job_id}: could not send its alert: {e}", flush=True)


def reap_stale_runs(db: Database, docker: DockerControl, timeout: int,
                    now: dt.datetime | None = None, on_event: OnEvent | None = None) -> int:
    """Fail runs still "running" past the job timeout. ``launch`` always closes a
    run within it, so such a run lost its control plane to a restart, and would
    otherwise make ``due_jobs`` skip the job forever.

    The container outlives the control plane that started it, so remove it first:
    closing the run while it lives would let a second copy start beside it. If it
    can't be removed the run stays open and the next tick tries again."""
    cutoff = (now or _utcnow()) - dt.timedelta(seconds=timeout + 60)
    with db.session() as s:
        stale = [(r.id, r.cron_job_id)
                 for r in s.query(CronRun).filter_by(status="running").all()
                 if _as_utc(r.started_at) < cutoff]
    reaped = 0
    for run_id, job_id in stale:
        try:
            docker.remove_job(_job_container(job_id, run_id))
        except Exception as e:  # noqa: BLE001 — retry on the next tick
            print(f"[koyra:cron] run {run_id} is stale but still open: {e}", flush=True)
            continue
        with db.session() as s:
            run = s.get(CronRun, run_id)
            if run is None or run.status != "running":
                continue
            run.status = "failed"
            run.finished_at = _utcnow()
            run.log = ("[koyra] interrupted: the control plane restarted during this "
                       "run, so its result and output are unknown")
            s.commit()
            reaped += 1
        report_change(db, job_id, on_event)
    return reaped


def open_run(db: Database, settings: Settings, crypto: CryptoBox, cron_job_id: int,
             now: dt.datetime | None = None) -> tuple[int, dict | Exception] | None:
    """Record a ``CronRun`` as started. Returns its id and what ``finish_run``
    needs: the arguments of the job, or why it cannot start. None if the app has
    no live deploy yet (nothing to run) or the job/app vanished."""
    now = now or _utcnow()
    with db.session() as s:
        job = s.get(CronJob, cron_job_id)
        if job is None:
            return None
        app = s.get(App, job.app_id)
        if app is None:
            return None
        live = (s.query(Deploy).filter_by(app_id=app.id, status="live")
                .order_by(Deploy.id.desc()).first())
        if live is None or not live.commit:
            return None  # never successfully deployed → no image to run
        # Deploys tag images `<commit12>-<build-args-hash>` (deployer.py); the
        # bare commit tag stopped being pushed when that scheme landed, so
        # resolve the live deploy's tag from BuiltImage. The bare-tag fallback
        # covers apps whose last deploy predates the args-hash scheme.
        built = (s.query(BuiltImage)
                 .filter(BuiltImage.app_id == app.id,
                         BuiltImage.tag.like(f"%:{live.commit[:12]}-%"))
                 .order_by(BuiltImage.id.desc()).first())
        image = (built.tag if built else
                 f"{settings.registry}/koyra-app-{app.name}:{live.commit[:12]}")
        spec: dict | Exception
        try:
            env = {e.key: e.value for e in app.env_vars}
            env.update({sec.key: crypto.decrypt(sec.value_encrypted) for sec in app.secrets})
            for k in (MANIFEST_ENV, GIT_TOKEN_SECRET):   # deployer-only, never in the app
                env.pop(k, None)
            ar = s.get(AppRedis, app.id)
            if ar is not None:
                env["REDIS_URL"] = redisbus.redis_url(
                    ar.username, crypto.decrypt(ar.password_encrypted),
                    settings.redis_host, settings.redis_port)
            spec = {"image": image, "command": job.command, "env": env}
        except Exception as exc:  # noqa: BLE001 - shown as a failed run
            spec = RuntimeError(f"could not decrypt the app's secrets ({type(exc).__name__}). "
                                "Was KOYRA_SECRET_KEY changed?")
        # Mark the fire time + open the run BEFORE launching so a concurrent tick
        # (or manual trigger) sees it as running and skips.
        job.last_run_at = now
        run = CronRun(cron_job_id=job.id, status="running", started_at=now)
        s.add(run)
        s.commit()
        return run.id, spec


def finish_run(db: Database, docker: DockerControl, settings: Settings, cron_job_id: int,
               run_id: int, spec: dict | Exception, on_event: OnEvent | None = None) -> None:
    """Run the job to completion and record how it ended."""
    name = _job_container(cron_job_id, run_id)
    status, exit_code, log = "success", 0, ""
    try:
        if isinstance(spec, Exception):
            raise spec
        exit_code, log = docker.run_job(name, spec["image"], spec["command"], env=spec["env"],
                                        networks=[settings.traefik_network],
                                        timeout=settings.cron_job_timeout)
        log = newest_part(log, LOG_CHARS)
        status = "success" if exit_code == 0 else "failed"
    except Exception as exc:  # noqa: BLE001 — record the failure, never raise out
        status, exit_code = "failed", None
        log = f"[koyra] cron run error: {exc}"

    with db.session() as s:
        run = s.get(CronRun, run_id)
        if run is not None:
            run.status, run.exit_code, run.log = status, exit_code, log
            run.finished_at = _utcnow()
            s.commit()
    report_change(db, cron_job_id, on_event)


def launch(db: Database, docker: DockerControl, settings: Settings,
           crypto: CryptoBox, cron_job_id: int, *,
           now: dt.datetime | None = None, on_event: OnEvent | None = None) -> int | None:
    """Run one cron job to completion from the app's live image. Returns the run
    id, or None if there was nothing to run."""
    opened = open_run(db, settings, crypto, cron_job_id, now)
    if opened is None:
        return None
    finish_run(db, docker, settings, cron_job_id, *opened, on_event=on_event)
    return opened[0]


class CronScheduler:
    def __init__(self, db: Database, docker: DockerControl, settings: Settings,
                 crypto: CryptoBox, tick_seconds: int = 30,
                 on_event: OnEvent | None = None):
        self.db = db
        self.docker = docker
        self.settings = settings
        self.crypto = crypto
        self.tick = tick_seconds
        self.on_event = on_event
        self._stop = threading.Event()
        self._reaper: threading.Thread | None = None

    def _spawn(self, cron_job_id: int) -> None:
        # Each job runs in its own thread so a long job never blocks the loop or
        # other jobs; the running-status check keeps it from double-firing.
        threading.Thread(
            target=launch,
            args=(self.db, self.docker, self.settings, self.crypto, cron_job_id),
            kwargs={"on_event": self.on_event}, daemon=True).start()

    def _reap(self) -> None:
        try:
            reap_stale_runs(self.db, self.docker, self.settings.cron_job_timeout,
                            on_event=self.on_event)
        except Exception as e:  # noqa: BLE001 — retry on the next tick
            print(f"[koyra:cron] stale-run check failed: {e}", flush=True)

    def _start_reaper(self) -> None:
        # Own thread, one at a time: removing a stuck container can take 30s and
        # must not hold up other apps' jobs.
        if self._reaper is None or not self._reaper.is_alive():
            self._reaper = threading.Thread(target=self._reap, daemon=True)
            self._reaper.start()

    def run(self) -> None:
        self._stop.wait(min(self.tick, 30))   # let startup settle
        while not self._stop.is_set():
            try:
                self._start_reaper()
                for jid in due_jobs(self.db):
                    self._spawn(jid)
            except Exception:  # noqa: BLE001 — never let the loop die
                pass
            self._stop.wait(self.tick)

    def start(self) -> None:
        threading.Thread(target=self.run, daemon=True).start()
