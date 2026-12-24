"""Native uptime monitor: periodically probes each live app's public URL,
records samples, tracks up/down with debounce, and reports transitions.

``check_once`` is pure w.r.t. I/O (prober + now injected) so it's unit-tested;
``UptimeMonitor.run`` is the background loop.
"""
from __future__ import annotations

import datetime as dt
import threading
from typing import Callable

import httpx

from koyracloud.db import Database
from koyracloud.models import App, UptimeSample, UptimeState
from koyracloud.schemas import utc_iso

# prober(url) -> ok: a server responded (any status < 500) within the timeout.
Prober = Callable[[str], bool]
SAMPLE_RETENTION = dt.timedelta(days=7)
DOWN_THRESHOLD = 2  # consecutive failures before declaring DOWN (debounce)


def http_prober(url: str, timeout: float = 10.0) -> bool:
    try:
        r = httpx.get(url, timeout=timeout, follow_redirects=True)
        return r.status_code < 500
    except Exception:
        return False


def _primary_host(app: App) -> str | None:
    d = next((d for d in app.domains if d.is_primary), None) or (
        app.domains[0] if app.domains else None)
    return d.host if d else None


def check_once(db: Database, prober: Prober, *, now: dt.datetime | None = None,
               down_threshold: int = DOWN_THRESHOLD,
               services: Callable[[], dict] | None = None) -> list[tuple[int, str]]:
    """Probe every app that has gone live + has a host. Returns transitions as
    (app_id, "up"|"down").

    ``services`` lists the swarm services. An app without one is down whatever
    the probe says: Traefik answers its address with a 404, which looks like an
    app that has no page at "/" (#100).

    Probes run with no DB session open. A sweep takes about a second per app,
    and doing it inside one session held SQLite's write lock for the whole
    sweep, so other writes failed with 'database is locked' (#127)."""
    now = now or dt.datetime.now(dt.timezone.utc)
    targets: list[tuple[int, str, str]] = []
    with db.session() as s:
        for app in s.query(App).all():
            host = _primary_host(app)
            if host and any(d.status == "live" for d in app.deploys):
                targets.append((app.id, app.name, host))
    probed = [(app_id, name, prober(f"https://{host}/")) for app_id, name, host in targets]
    try:
        running = services() if services else None
    except Exception:  # noqa: BLE001 - docker did not answer: go by the probes
        running = None
    results = [(app_id, ok and (running is None or f"koyra-{name}_{name}" in running))
               for app_id, name, ok in probed]

    transitions: list[tuple[int, str]] = []
    with db.session() as s:
        for app_id, ok in results:
            if s.get(App, app_id) is None:
                continue  # deleted mid-sweep
            s.add(UptimeSample(app_id=app_id, ts=now, ok=ok))
            st = s.get(UptimeState, app_id) or UptimeState(app_id=app_id)
            st.last_checked = now
            if ok:
                st.consecutive_fail = 0
                if st.up is not True:
                    was_down = st.up is False  # recovery only alerts after a down
                    st.up = True
                    st.up_since = now
                    if was_down:
                        transitions.append((app_id, "up"))
            else:
                st.consecutive_fail += 1
                if st.consecutive_fail >= down_threshold and st.up is not False:
                    st.up = False
                    st.up_since = now
                    transitions.append((app_id, "down"))
            s.add(st)
        # prune old samples
        cutoff = now - SAMPLE_RETENTION
        s.query(UptimeSample).filter(UptimeSample.ts < cutoff).delete()
        s.commit()
    return transitions


def uptime_summary(db: Database, app_id: int, now: dt.datetime | None = None) -> dict:
    now = now or dt.datetime.now(dt.timezone.utc)
    with db.session() as s:
        st = s.get(UptimeState, app_id)
        day = now - dt.timedelta(hours=24)
        samples = s.query(UptimeSample).filter(
            UptimeSample.app_id == app_id, UptimeSample.ts >= day).all()
        total = len(samples)
        okc = sum(1 for x in samples if x.ok)
        pct = round(100.0 * okc / total, 2) if total else None
        return {
            "up": st.up if st else None,
            "since": utc_iso(st.up_since) if st else None,
            "last_checked": utc_iso(st.last_checked) if st else None,
            "uptime_24h": pct,
            "samples_24h": total,
        }


class UptimeMonitor:
    def __init__(self, db: Database, interval: int,
                 on_transition: Callable[[int, str], None] | None = None,
                 prober: Prober = http_prober,
                 services: Callable[[], dict] | None = None):
        self.db = db
        self.interval = interval
        self.on_transition = on_transition
        self.prober = prober
        self.services = services
        self._stop = threading.Event()

    def run(self):
        # initial delay so the app finishes starting before the first sweep
        self._stop.wait(min(self.interval, 30))
        while not self._stop.is_set():
            try:
                for app_id, state in check_once(self.db, self.prober, services=self.services):
                    if self.on_transition:
                        self.on_transition(app_id, state)
            except Exception:  # noqa: BLE001 — never let the loop die
                pass
            self._stop.wait(self.interval)

    def start(self):
        threading.Thread(target=self.run, daemon=True).start()
