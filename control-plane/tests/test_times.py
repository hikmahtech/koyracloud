"""#170: every time the API sends is UTC and says so."""
import datetime as dt
import re

from koyracloud import auth
from koyracloud.models import ApiToken, CronJob, CronRun, UptimeState, Waitlist
from koyracloud.schemas import utc_iso

UTC = dt.timezone.utc
ISO_START = re.compile(r"^\d{4}-\d\d-\d\dT\d\d:\d\d")
ISO_UTC = re.compile(r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(\.\d+)?Z$")


def test_utc_iso():
    assert utc_iso(None) is None
    # naive (as SQLite returns it) is UTC already
    assert utc_iso(dt.datetime(2026, 12, 24, 10, 15)) == "2026-12-24T10:15:00Z"
    assert utc_iso(dt.datetime(2026, 12, 24, 10, 15, 0, 5, tzinfo=UTC)) == "2026-12-24T10:15:00.000005Z"
    ist = dt.timezone(dt.timedelta(hours=5, minutes=30))
    assert utc_iso(dt.datetime(2026, 12, 24, 15, 45, tzinfo=ist)) == "2026-12-24T10:15:00Z"


def _times(node, path=""):
    if isinstance(node, dict):
        for k, v in node.items():
            yield from _times(v, f"{path}.{k}")
    elif isinstance(node, list):
        for i, v in enumerate(node):
            yield from _times(v, f"{path}[{i}]")
    elif isinstance(node, str) and ISO_START.match(node):
        yield path, node


def test_every_get_endpoint_sends_times_as_utc_with_a_zone(client, env):
    """Walks every GET /api route, so a new endpoint that sends a bare
    ``isoformat()`` fails here."""
    aid = client.post("/api/apps", json={"name": "tz", "auto_deploy": True,
                      "repo_url": "https://github.com/o/r"}).json()["id"]
    did = client.post(f"/api/apps/{aid}/deploys").json()["id"]
    now = dt.datetime.now(UTC)
    with env["db"].session() as s:
        job = CronJob(app_id=aid, name="j", schedule="30 21 * * *", command="true",
                      last_run_at=now)
        s.add(job)
        s.flush()
        run = CronRun(cron_job_id=job.id, status="success", exit_code=0, finished_at=now)
        s.add(run)
        s.add(UptimeState(app_id=aid, up=True, up_since=now, last_checked=now))
        s.add(ApiToken(name="t", token_sha256=auth.hash_api_token("x"), created_by="tester",
                       last_used_at=now, revoked_at=now))
        s.add(Waitlist(email="a@b.co", site_count="1-2"))
        s.commit()
        ids = {"app_id": aid, "deploy_id": did, "job_id": job.id, "run_id": run.id}

    seen, fields = 0, set()
    for route in client.app.routes:
        path = getattr(route, "path", "")
        if "GET" not in getattr(route, "methods", ()) or not path.startswith("/api/"):
            continue
        try:
            url = path.format(**ids)
        except KeyError:
            continue                       # needs an id this test has no row for
        if url.endswith("/logs") and "deploys" in url:
            continue                       # the SSE stream: text, no time fields
        r = client.get(url, follow_redirects=False)
        if r.status_code != 200 or "json" not in r.headers.get("content-type", ""):
            continue
        seen += 1
        for where, value in _times(r.json()):
            assert ISO_UTC.match(value), f"GET {url} {where} = {value!r} has no UTC zone"
            fields.add(where.rsplit(".", 1)[-1])
    assert seen > 15
    # not vacuous: the times this test planted were all found
    assert {"created_at", "finished_at", "last_deployed_at", "last_run_at", "next_run_at",
            "started_at", "since", "last_checked", "last_used_at", "revoked_at"} <= fields


def test_cron_next_run_follows_the_scheduler_rule(client, env):
    aid = client.post("/api/apps", json={"name": "nx",
                      "repo_url": "https://github.com/o/r"}).json()["id"]
    with env["db"].session() as s:
        s.add(CronJob(app_id=aid, name="nightly", schedule="30 21 * * *", command="true",
                      last_run_at=dt.datetime(2026, 12, 23, 21, 30, 4, tzinfo=UTC)))
        s.add(CronJob(app_id=aid, name="off", schedule="* * * * *", command="true",
                      enabled=False))
        s.commit()
    cron = {c["name"]: c for c in client.get(f"/api/apps/{aid}/background").json()["cron"]}
    assert cron["nightly"]["next_run_at"] == "2026-12-24T21:30:00Z"
    assert cron["nightly"]["last_run_at"] == "2026-12-23T21:30:04Z"
    assert cron["off"]["next_run_at"] is None
