"""Prometheus metrics for the control plane, rendered as text on each scrape.

``render`` is pure w.r.t. process state: everything is computed from a DB session
(+ an injected Redis pinger), so there is no background metric state to keep, it
is restart-safe, and it is unit-tested. It exposes ONLY what the platform
uniquely knows — per-app external uptime (from ``monitor``), app/deploy counts,
and Redis reachability. Container CPU/memory/restarts and task-replica health
already come from cadvisor / node-exporter / swarm-exporter on the swarm.
"""
from __future__ import annotations

import datetime as dt
from typing import Callable

from sqlalchemy import distinct, func

from koyracloud.backup import BackupLoop
from koyracloud.db import Database
from koyracloud.models import App, CronJob, CronRun, Deploy, Hit, UptimeState
from koyracloud.monitor import _primary_host

# A Redis pinger returns True when the control plane can reach the shared Redis.
# None means Redis isn't configured on this instance — the metric is then omitted.
RedisPing = Callable[[], bool]
# Number of apps whose Redis ACL user is missing; None when Redis can't be asked.
RedisUsersMissing = Callable[[], "int | None"]


def _esc(v: str) -> str:
    return str(v).replace("\\", "\\\\").replace('"', '\\"')


def _metric(name: str, value, labels: dict[str, str] | None = None) -> str:
    if labels:
        inner = ",".join(f'{k}="{_esc(v)}"' for k, v in labels.items())
        return f"{name}{{{inner}}} {value}"
    return f"{name} {value}"


def render(db: Database, *, redis_ping: RedisPing | None = None,
           redis_users_missing: RedisUsersMissing | None = None,
           backups: BackupLoop | None = None,
           alerts_failed: dict[str, int] | None = None,
           now: dt.datetime | None = None) -> str:
    """Render the full /metrics body (text exposition format 0.0.4)."""
    now = now or dt.datetime.now(dt.timezone.utc)
    out: list[str] = []
    with db.session() as s:
        apps = s.query(App).all()
        live = sum(1 for a in apps if any(d.status == "live" for d in a.deploys))

        out += ["# HELP koyracloud_apps_total Apps known to the control plane.",
                "# TYPE koyracloud_apps_total gauge",
                _metric("koyracloud_apps_total", len(apps))]
        out += ["# HELP koyracloud_apps_live Apps with at least one live deploy.",
                "# TYPE koyracloud_apps_live gauge",
                _metric("koyracloud_apps_live", live)]

        # Per-app external uptime, from the monitor's debounced state. Only apps
        # with a known state (up is not None) are emitted, so a never-probed app
        # never looks "down".
        out += ["# HELP koyracloud_app_up Hosted app reachable on its public URL (1/0).",
                "# TYPE koyracloud_app_up gauge"]
        states = {st.app_id: st for st in s.query(UptimeState).all()}
        for a in apps:
            st = states.get(a.id)
            host = _primary_host(a)
            if st is None or st.up is None or not host:
                continue
            out.append(_metric("koyracloud_app_up", 1 if st.up else 0,
                               {"app": a.name, "host": host}))

        # Deploy rows by status (append-only table → counter semantics).
        out += ["# HELP koyracloud_deploys_total Deploy attempts by status.",
                "# TYPE koyracloud_deploys_total counter"]
        for status, count in s.query(Deploy.status, func.count()).group_by(Deploy.status):
            out.append(_metric("koyracloud_deploys_total", count, {"status": status}))

        # The newest finished run of each job. The email goes out once, when a job
        # starts to fail; this stays 1 for as long as it does.
        newest = (s.query(func.max(CronRun.id)).filter(CronRun.status.in_(("success", "failed")))
                  .group_by(CronRun.cron_job_id))
        out += ["# HELP koyracloud_cron_last_run_failed The newest finished run of a cron job failed (1/0).",
                "# TYPE koyracloud_cron_last_run_failed gauge"]
        for app_name, job, status in (
                s.query(App.name, CronJob.name, CronRun.status)
                .join(CronJob, CronJob.app_id == App.id)
                .join(CronRun, CronRun.cron_job_id == CronJob.id)
                .filter(CronRun.id.in_(newest)).order_by(App.name, CronJob.name)):
            out.append(_metric("koyracloud_cron_last_run_failed", int(status == "failed"),
                               {"app": app_name, "job": job}))

        # Per-app usage from the built-in analytics beacon. Only apps that embed
        # /_k/a.js report hits; every app gets a series (0 when none) so each is
        # visible. Visitors are the cookieless daily-rotating hash → a privacy-
        # safe "active users" proxy.
        views = dict(s.query(Hit.app_id, func.count()).group_by(Hit.app_id).all())
        visitors = dict(s.query(Hit.app_id, func.count(distinct(Hit.visitor)))
                        .filter(Hit.ts >= now - dt.timedelta(hours=24))
                        .group_by(Hit.app_id).all())
        out += ["# HELP koyracloud_app_views_total Pageviews from the analytics beacon (all time).",
                "# TYPE koyracloud_app_views_total counter"]
        for a in apps:
            out.append(_metric("koyracloud_app_views_total", views.get(a.id, 0), {"app": a.name}))
        out += ["# HELP koyracloud_app_visitors_24h Unique cookieless visitors in the last 24h.",
                "# TYPE koyracloud_app_visitors_24h gauge"]
        for a in apps:
            out.append(_metric("koyracloud_app_visitors_24h", visitors.get(a.id, 0), {"app": a.name}))

    redis_up = redis_ping is not None and redis_ping()
    if redis_ping is not None:
        out += ["# HELP koyracloud_redis_up Control plane can reach the shared Redis (1/0).",
                "# TYPE koyracloud_redis_up gauge",
                _metric("koyracloud_redis_up", 1 if redis_up else 0)]

    # redis_up pings as the admin user, which survives a Redis restart; the
    # per-app users do not. This is the signal that apps can log in.
    # Not asked when the ping failed: a second timeout could outlast the scrape,
    # and then redis_up 0 would be lost too.
    missing = redis_users_missing() if redis_up and redis_users_missing else None
    if missing is not None:
        out += ["# HELP koyracloud_redis_acl_users_missing Apps whose Redis user is missing, so they cannot log in.",
                "# TYPE koyracloud_redis_acl_users_missing gauge",
                _metric("koyracloud_redis_acl_users_missing", missing)]

    if alerts_failed is not None:
        out += ["# HELP koyracloud_alerts_failed_total Alerts that were not delivered, since start.",
                "# TYPE koyracloud_alerts_failed_total counter",
                *(_metric("koyracloud_alerts_failed_total", n, {"channel": c})
                  for c, n in sorted(alerts_failed.items()))]

    if backups is not None:
        out += ["# HELP koyracloud_backup_age_seconds Seconds since the last good DB backup (since start if none).",
                "# TYPE koyracloud_backup_age_seconds gauge",
                _metric("koyracloud_backup_age_seconds", backups.age_seconds()),
                "# HELP koyracloud_backup_snapshots Snapshots in the backup directory after the last good backup.",
                "# TYPE koyracloud_backup_snapshots gauge",
                _metric("koyracloud_backup_snapshots", backups.snapshots)]

    return "\n".join(out) + "\n"
