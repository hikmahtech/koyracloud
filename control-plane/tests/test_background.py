"""Workers + cron + shared-Redis: provisioning, scheduler, and a full deploy."""
import datetime as dt
import threading
from dataclasses import replace

import httpx
import pytest

from koyracloud import redisbus, scheduler
from koyracloud.deployer import Deployer, _DeployLog
from koyracloud.docker_ctl import LOG_CUT_NOTICE
from koyracloud.manifest import parse_manifest
from koyracloud.models import App, AppLocalData, AppPin, AppRedis, BuiltImage, CronJob, CronRun, Deploy, EnvVar

from conftest import FakeDocker, make_fake_cloner

BG_MANIFEST = """
name: bg
runtime: python
start: uvicorn app:app
port: 8000
redis: true
persist: [data]
workers:
  - name: events
    start: python -m app.worker
cron:
  - name: nightly
    schedule: "0 2 * * *"
    command: python -m app.jobs.nightly
"""


def _now():
    return dt.datetime.now(dt.timezone.utc)


def _make_app(db, name="bg", *, live=False):
    with db.session() as s:
        app = App(name=name, repo_url="https://github.com/o/r", branch="main",
                  owner_login="tester", subdomain_token="abc123")
        s.add(app)
        s.flush()
        if live:
            s.add(Deploy(app_id=app.id, ref="main", status="live",
                         commit="deadbeefcafef00dba5eba11c0ffee0011223344"))
        s.commit()
        return app.id


# --- redisbus (pure) --------------------------------------------------------
def test_acl_args_scope_and_deny_dangerous():
    args = redisbus.acl_setuser_args("app-bg", "pw", "bg")
    assert "~bg:*" in args and "&bg:*" in args
    assert "-@dangerous" in args and "-@admin" in args
    assert ">pw" in args and "on" in args and args[0] == "reset"


def test_redis_url_format():
    assert redisbus.redis_url("app-bg", "pw", "redis", 6379) == "redis://app-bg:pw@redis:6379/0"


# --- redisbus.provision -----------------------------------------------------
def test_provision_creates_user_and_is_stable(env):
    app_id = _make_app(env["db"])
    admin = env["redis_admin"]
    url1 = redisbus.provision(env["db"], env["crypto"], env["settings"], admin, app_id, "bg")
    url2 = redisbus.provision(env["db"], env["crypto"], env["settings"], admin, app_id, "bg")
    assert url1 == url2                       # stable across redeploys
    assert url1.startswith("redis://app-bg:") and url1.endswith("@redis:6379/0")
    assert admin.users["app-bg"]["prefix"] == "bg"
    with env["db"].session() as s:
        assert s.get(AppRedis, app_id) is not None  # one stored credential


def test_redis_restart_restores_missing_acl_users_only(env):
    db, crypto, admin = env["db"], env["crypto"], env["redis_admin"]
    for name in ("one", "two"):
        redisbus.provision(db, crypto, env["settings"], admin, _make_app(db, name), name)
    before = dict(admin.users)
    assert redisbus.restore_missing_users(db, crypto, admin) == []
    del admin.users["app-two"]                                # wiped by a restart
    assert redisbus.missing_users(db, admin) == ["app-two"]
    assert redisbus.restore_missing_users(db, crypto, admin) == ["app-two"]
    assert admin.users == before                              # same password + prefix


def test_restore_does_not_revive_an_app_deleted_meanwhile(env, monkeypatch):
    db, crypto, admin = env["db"], env["crypto"], env["redis_admin"]
    monkeypatch.setattr(redisbus, "missing_users", lambda *_: ["app-gone"])
    assert redisbus.restore_missing_users(db, crypto, admin) == []
    assert admin.users == {}


def test_restore_continues_past_a_bad_row(env):
    db, crypto, admin = env["db"], env["crypto"], env["redis_admin"]
    for name in ("one", "two"):
        redisbus.provision(db, crypto, env["settings"], admin, _make_app(db, name), name)
    with db.session() as s:
        s.query(AppRedis).filter_by(username="app-one").one().password_encrypted = "garbage"
        s.commit()
    admin.users.clear()
    assert redisbus.restore_missing_users(db, crypto, admin) == ["app-two"]


def test_reconciler_survives_an_unreachable_redis(env, capsys):
    class Down:
        def list_users(self):
            raise ConnectionError("nope")
    r = redisbus.AclReconciler(env["db"], env["crypto"], Down())
    r.tick()
    r.tick()
    assert capsys.readouterr().out.count("ACL check failed") == 1


def test_provision_fails_without_instance_redis(env):
    app_id = _make_app(env["db"])
    s = replace(env["settings"], redis_admin_password="")
    with pytest.raises(RuntimeError):
        redisbus.provision(env["db"], env["crypto"], s, env["redis_admin"], app_id, "bg")


# --- scheduler.due_jobs (pure w.r.t. now) -----------------------------------
def _add_cron(db, app_id, schedule="* * * * *", *, last_run=None, created=None):
    with db.session() as s:
        j = CronJob(app_id=app_id, name="nightly", schedule=schedule,
                    command="run", created_at=created or _now(), last_run_at=last_run)
        s.add(j)
        s.commit()
        return j.id


def test_due_jobs_fires_when_overdue(env):
    app_id = _make_app(env["db"])
    jid = _add_cron(env["db"], app_id, created=_now() - dt.timedelta(minutes=5))
    assert scheduler.due_jobs(env["db"], _now()) == [jid]


def test_due_jobs_not_due_before_schedule(env):
    app_id = _make_app(env["db"])
    # next 2am is in the future relative to a just-created job at an off hour
    base = dt.datetime(2026, 6, 16, 3, 0, tzinfo=dt.timezone.utc)
    _add_cron(env["db"], app_id, schedule="0 2 * * *", created=base)
    assert scheduler.due_jobs(env["db"], base + dt.timedelta(hours=1)) == []


def test_due_jobs_respects_last_run(env):
    app_id = _make_app(env["db"])
    jid = _add_cron(env["db"], app_id, last_run=_now() - dt.timedelta(minutes=5),
                    created=_now() - dt.timedelta(days=1))
    assert scheduler.due_jobs(env["db"], _now()) == [jid]
    # after running this minute, the next fire is in the future
    with env["db"].session() as s:
        s.get(CronJob, jid).last_run_at = _now()
        s.commit()
    assert scheduler.due_jobs(env["db"], _now()) == []


def test_due_jobs_skips_running(env):
    app_id = _make_app(env["db"])
    jid = _add_cron(env["db"], app_id, created=_now() - dt.timedelta(minutes=5))
    with env["db"].session() as s:
        s.add(CronRun(cron_job_id=jid, status="running", started_at=_now()))
        s.commit()
    assert scheduler.due_jobs(env["db"], _now()) == []


# --- scheduler.launch -------------------------------------------------------
def test_reap_unblocks_a_job_whose_run_was_orphaned_by_a_restart(env):
    db = env["db"]
    app_id = _make_app(db, live=True)
    started = _now() - dt.timedelta(hours=2)
    with db.session() as s:
        job = CronJob(app_id=app_id, name="j", schedule="0 * * * *", command="true",
                      created_at=started, last_run_at=started)
        s.add(job)
        s.flush()
        s.add(CronRun(cron_job_id=job.id, status="running", started_at=started))
        s.commit()
        jid = job.id
    assert scheduler.due_jobs(db) == []                       # wedged
    docker = env["docker"]
    # Inside the timeout the run may still be alive (old task, start-first update).
    assert scheduler.reap_stale_runs(db, docker, 600, now=started + dt.timedelta(seconds=600)) == 0
    assert docker.removed_jobs == []

    class Stuck:
        def remove_job(self, name):
            raise RuntimeError("daemon unreachable")
    # Its container may still run: keep skipping the job rather than start a copy.
    assert scheduler.reap_stale_runs(db, Stuck(), 600) == 0
    assert scheduler.due_jobs(db) == []

    assert scheduler.reap_stale_runs(db, docker, 600) == 1
    assert docker.removed_jobs == [f"koyra-cron-{jid}-1"]
    with db.session() as s:
        run = s.query(CronRun).one()
        assert run.status == "failed" and run.finished_at and "restarted" in run.log
    assert scheduler.due_jobs(db) == [jid]


def test_a_stuck_reaper_does_not_hold_up_other_jobs(env, monkeypatch):
    release, calls = threading.Event(), []

    def stuck(*_, **__):
        calls.append(1)
        release.wait(5)
    monkeypatch.setattr(scheduler, "reap_stale_runs", stuck)
    cs = scheduler.CronScheduler(env["db"], env["docker"], env["settings"], env["crypto"])
    cs._start_reaper()          # returns while the reaper is still stuck
    cs._start_reaper()          # and does not pile up a second one
    assert cs._reaper.is_alive() and calls == [1]
    release.set()
    cs._reaper.join(5)

    def broken(*_, **__):
        raise RuntimeError("db locked")
    monkeypatch.setattr(scheduler, "reap_stale_runs", broken)
    cs._reap()                  # logged, never raised


def test_failed_build_log_keeps_the_dev_deps_hint_without_env_values(env):
    db = env["db"]
    app_id = _make_app(db)
    with db.session() as s:
        s.add(EnvVar(app_id=app_id, key="NODE_ENV", value="production"))
        s.add(EnvVar(app_id=app_id, key="API_KEY", value="hunter2"))
        d = Deploy(app_id=app_id, ref="main", status="pending")
        s.add(d)
        s.commit()
        did = d.id

    def failing_build(tag, context_dir, build_args=None, dockerfile=None, flags=()):
        assert build_args["API_KEY"] == "hunter2"
        yield "sh: 1: tsc: not found"
        raise RuntimeError("`docker build` exited 1")
    env["docker"].image_build = failing_build
    env["deployer"].run_deploy(db, did)
    with db.session() as s:
        d = s.get(Deploy, did)
        assert d.status == "failed" and "--include=dev" in d.log and "hunter2" not in d.log


def test_failed_push_gets_no_hint_from_the_build_that_worked(env):
    db = env["db"]
    app_id = _make_app(db)
    with db.session() as s:
        s.add(EnvVar(app_id=app_id, key="NODE_ENV", value="production"))
        d = Deploy(app_id=app_id, ref="main", status="pending")
        s.add(d)
        s.commit()
        did = d.id

    def build(*_, **__):
        yield "sh: 1: git: not found"      # tolerated by the build step

    def failing_push(tag):
        yield "pushing"
        raise RuntimeError("`docker push` exited 1")
    env["docker"].image_build, env["docker"].image_push = build, failing_push
    env["deployer"].run_deploy(db, did)
    with db.session() as s:
        d = s.get(Deploy, did)
        assert d.status == "failed" and "docker push" in d.log and "Hint:" not in d.log


def test_launch_runs_job_and_records_success(env):
    app_id = _make_app(env["db"], live=True)
    jid = _add_cron(env["db"], app_id)
    run_id = scheduler.launch(env["db"], env["docker"], env["settings"],
                              env["crypto"], jid)
    assert run_id is not None
    job = env["docker"].jobs[0]
    assert job["command"] == "run"
    assert job["image"] == "reg:5000/koyra-app-bg:deadbeefcafe"
    with env["db"].session() as s:
        run = s.get(CronRun, run_id)
        assert run.status == "success" and run.exit_code == 0
        assert s.get(CronJob, jid).last_run_at is not None


def test_a_long_run_log_says_it_was_cut(env):
    jid = _add_cron(env["db"], _make_app(env["db"], live=True))
    for log, stored in (("x" * 10_000, "x" * 10_000),
                        ("PASSWORD=" + "s" * 90 + " ok" * 3320, LOG_CUT_NOTICE + ("ok " * 3320).strip()),
                        ("PASS=" + "a b " * 30 + "\n" + "ok\n" * 3320, LOG_CUT_NOTICE + "ok\n" * 3320),
                        ("a\n" + "ok\n" * 3333 + "z", LOG_CUT_NOTICE + "ok\n" * 3333 + "z"),
                        ("x" * 10_001, LOG_CUT_NOTICE)):
        env["docker"].job_log = log
        run_id = scheduler.launch(env["db"], env["docker"], env["settings"], env["crypto"], jid)
        with env["db"].session() as s:
            assert s.get(CronRun, run_id).log == stored


def test_launch_uses_built_image_tag_for_live_commit(env):
    # Deploys tag images `<commit12>-<args-hash>`; launch must run THAT tag,
    # not the bare commit tag (which is no longer pushed).
    app_id = _make_app(env["db"], live=True)
    with env["db"].session() as s:
        s.add(BuiltImage(app_id=app_id,
                         tag="reg:5000/koyra-app-bg:deadbeefcafe-aabbccddeeff"))
        s.commit()
    jid = _add_cron(env["db"], app_id)
    scheduler.launch(env["db"], env["docker"], env["settings"], env["crypto"], jid)
    assert (env["docker"].jobs[0]["image"]
            == "reg:5000/koyra-app-bg:deadbeefcafe-aabbccddeeff")


def test_repo_url_change_keeps_the_image_cron_runs_from(client, env):
    """Editing an app's repo_url must leave its BuiltImage rows alone. launch()
    resolves the live deploy's image from them, so forgetting them would make
    every cron run between the edit and the next deploy ask for a tag that was
    never pushed. Keeping them is also correct: a commit sha pins its tree, so
    the image is the same code whichever URL it was cloned from."""
    aid = client.post("/api/apps", json={"name": "bg",
                      "repo_url": "https://github.com/acme/old"}).json()["id"]
    client.post(f"/api/apps/{aid}/deploys", json={})
    built_tag = env["docker"].builds[0][0]
    assert "-" in built_tag.rsplit(":", 1)[1]   # <commit12>-<args-hash>, not a bare commit
    jid = _add_cron(env["db"], aid)

    assert client.patch(f"/api/apps/{aid}",
                        json={"repo_url": "https://github.com/acme/new"}).status_code == 200
    with env["db"].session() as s:
        assert [b.tag for b in s.query(BuiltImage).filter_by(app_id=aid).all()] == [built_tag]

    scheduler.launch(env["db"], env["docker"], env["settings"], env["crypto"], jid)
    assert env["docker"].jobs[-1]["image"] == built_tag


def test_launch_records_failure_on_nonzero_exit(env):
    app_id = _make_app(env["db"], live=True)
    jid = _add_cron(env["db"], app_id)
    env["docker"].job_exit = 1
    run_id = scheduler.launch(env["db"], env["docker"], env["settings"],
                              env["crypto"], jid)
    with env["db"].session() as s:
        assert s.get(CronRun, run_id).status == "failed"


def test_cron_alerts_on_the_change_only(env):
    app_id = _make_app(env["db"], live=True)
    jid = _add_cron(env["db"], app_id)
    with env["db"].session() as s:
        name = s.get(CronJob, jid).name
    seen = []
    for code in (0, 3, 3, 0, 0):
        env["docker"].job_exit = code
        scheduler.launch(env["db"], env["docker"], env["settings"], env["crypto"], jid,
                         on_event=lambda *a: seen.append(a))
    assert seen == [(app_id, "cron_failed", f"{name} (exit code 3)", f"cron:{name}"),
                    (app_id, "cron_recovered", name, f"cron:{name}")]


def test_cron_alert_with_overlapping_runs(env):
    """Run 1 is still going when run 2 succeeds; then run 1 fails."""
    jid = _add_cron(env["db"], _make_app(env["db"], live=True))
    seen = []

    def report():
        scheduler.report_change(env["db"], jid, lambda *a: seen.append(a[1]))
    with env["db"].session() as s:
        s.add_all([CronRun(id=1, cron_job_id=jid, status="running"),
                   CronRun(id=2, cron_job_id=jid, status="success")])
        s.commit()
    report()
    with env["db"].session() as s:
        s.get(CronRun, 1).status = "failed"
        s.commit()
    report()
    assert seen == []           # the newest run is fine


def test_missed_cron_alert_goes_out_with_the_next_run(env, monkeypatch, capsys):
    jid = _add_cron(env["db"], _make_app(env["db"], live=True))
    env["docker"].job_exit = 1
    seen = []
    args = (env["db"], env["docker"], env["settings"], env["crypto"], jid)
    with monkeypatch.context() as m:
        m.setattr(env["db"], "session", _locked_after(env["db"], 2))
        scheduler.launch(*args, on_event=lambda *a: seen.append(a[1]))   # does not raise
    assert seen == [] and "could not send its alert" in capsys.readouterr().out
    scheduler.launch(*args, on_event=lambda *a: seen.append(a[1]))
    assert seen == ["cron_failed"]


def test_cron_alert_waits_for_an_address(env):
    jid = _add_cron(env["db"], _make_app(env["db"], live=True))
    env["docker"].job_exit = 1
    args, seen = (env["db"], env["docker"], env["settings"], env["crypto"], jid), []
    scheduler.launch(*args, on_event=lambda *a: False)      # nowhere to send it
    scheduler.launch(*args, on_event=lambda *a: seen.append(a[1]))
    assert seen == ["cron_failed"]


def _locked_after(db, good):
    """db.session, but every call after the first ``good`` ones fails."""
    real, calls = db.session, []

    def session():
        calls.append(1)
        if len(calls) > good:
            raise RuntimeError("database is locked")
        return real()
    return session


def test_deploy_reads_failed_while_the_webhook_goes_out(env, monkeypatch):
    import koyracloud.deployer as dep_mod
    app_id = _make_app(env["db"])
    did = _mk_deploy(env["db"], app_id)
    during = []

    def post(*_, **__):
        with env["db"].session() as s:
            during.append(s.get(Deploy, did).status)
        return httpx.Response(200)
    monkeypatch.setattr(dep_mod.httpx, "post", post)
    Deployer(settings=env["settings"], docker=_CrashingDocker(), crypto=env["crypto"],
             cloner=make_fake_cloner(NOTIFY_MANIFEST),
             redis_admin=env["redis_admin"]).run_deploy(env["db"], did)
    assert during == ["failed"]     # the receiver may look it up; a restart must not redeploy it


def test_interrupted_cron_run_alerts(env):
    app_id = _make_app(env["db"], live=True)
    jid = _add_cron(env["db"], app_id)
    with env["db"].session() as s:
        s.add(CronRun(cron_job_id=jid, status="running", started_at=_now() - dt.timedelta(hours=2)))
        s.commit()
    seen = []
    scheduler.reap_stale_runs(env["db"], env["docker"], 600, on_event=lambda *a: seen.append(a))
    assert [e[:2] for e in seen] == [(app_id, "cron_failed")] and "did not finish" in seen[0][2]


def test_launch_skips_without_live_deploy(env):
    app_id = _make_app(env["db"], live=False)
    jid = _add_cron(env["db"], app_id)
    assert scheduler.launch(env["db"], env["docker"], env["settings"],
                            env["crypto"], jid) is None
    assert env["docker"].jobs == []


def test_launch_injects_redis_url_when_provisioned(env):
    app_id = _make_app(env["db"], live=True)
    redisbus.provision(env["db"], env["crypto"], env["settings"],
                       env["redis_admin"], app_id, "bg")
    jid = _add_cron(env["db"], app_id)
    scheduler.launch(env["db"], env["docker"], env["settings"], env["crypto"], jid)
    assert env["docker"].jobs[0]["env"]["REDIS_URL"].startswith("redis://app-bg:")


# --- full deploy: workers + cron + redis ------------------------------------
def test_deploy_renders_workers_provisions_redis_persists_cron(env):
    app_id = _make_app(env["db"])
    deployer = Deployer(settings=env["settings"], docker=env["docker"],
                        crypto=env["crypto"], cloner=make_fake_cloner(BG_MANIFEST),
                        redis_admin=env["redis_admin"])
    with env["db"].session() as s:
        dep = Deploy(app_id=app_id, ref="main", status="pending")
        s.add(dep)
        s.commit()
        deploy_id = dep.id

    deployer.run_deploy(env["db"], deploy_id)

    with env["db"].session() as s:
        assert s.get(Deploy, deploy_id).status == "live"

    stack_name, stack = env["docker"].deployed[-1]
    assert set(stack["services"]) == {"bg", "bg-events"}
    web_env = stack["services"]["bg"]["environment"]
    assert web_env["REDIS_URL"].startswith("redis://app-bg:")
    assert stack["services"]["bg-events"]["command"] == ["sh", "-c", "python -m app.worker"]
    # Redis user provisioned, cron job persisted
    assert "app-bg" in env["redis_admin"].users
    with env["db"].session() as s:
        assert s.get(AppRedis, app_id) is not None
        jobs = s.query(CronJob).filter_by(app_id=app_id).all()
        assert [j.name for j in jobs] == ["nightly"]


def test_deploy_pins_stateful_app_and_records_node(env):
    with env["db"].session() as s:
        app = App(name="pinned", repo_url="https://github.com/o/r", branch="main",
                  owner_login="tester", subdomain_token="pin123")
        s.add(app)
        s.flush()
        s.add(AppPin(app_id=app.id))  # pinned, node not yet learned
        dep = Deploy(app_id=app.id, ref="main", status="pending")
        s.add(dep)
        s.commit()
        app_id, deploy_id = app.id, dep.id

    deployer = Deployer(settings=env["settings"], docker=env["docker"],
                        crypto=env["crypto"],
                        cloner=make_fake_cloner("name: pinned\nruntime: python\n"
                                                "start: uvicorn app:app\nport: 8000\n"),
                        redis_admin=env["redis_admin"])
    deployer.run_deploy(env["db"], deploy_id)

    # The node the (fake) running service reports gets recorded...
    with env["db"].session() as s:
        assert s.get(Deploy, deploy_id).status == "live"
        assert s.get(AppPin, app_id).node == "node1"
    # ...and the deployed stack carries the swarm placement constraint.
    _, stack = env["docker"].deployed[-1]
    assert stack["services"]["pinned"]["deploy"]["placement"]["constraints"] == \
        ["node.hostname == node1"]


def test_deploy_fails_when_redis_requested_but_unconfigured(env):
    app_id = _make_app(env["db"])
    s_no_redis = replace(env["settings"], redis_admin_password="")
    deployer = Deployer(settings=s_no_redis, docker=env["docker"],
                        crypto=env["crypto"], cloner=make_fake_cloner(BG_MANIFEST),
                        redis_admin=env["redis_admin"])
    with env["db"].session() as s:
        dep = Deploy(app_id=app_id, ref="main", status="pending")
        s.add(dep)
        s.commit()
        deploy_id = dep.id
    deployer.run_deploy(env["db"], deploy_id)
    with env["db"].session() as s:
        assert s.get(Deploy, deploy_id).status == "failed"


def test_sync_cron_removes_dropped_jobs(env):
    app_id = _make_app(env["db"], live=True)
    deployer = Deployer(settings=env["settings"], docker=env["docker"],
                        crypto=env["crypto"], redis_admin=env["redis_admin"])
    from koyracloud.manifest import parse_manifest
    deployer._sync_cron_jobs(env["db"], app_id, parse_manifest(BG_MANIFEST))
    deployer._sync_cron_jobs(env["db"], app_id,
                             parse_manifest("name: bg\nstart: y\nport: 8000\n"))
    with env["db"].session() as s:
        assert s.query(CronJob).filter_by(app_id=app_id).count() == 0


# --- API endpoints ----------------------------------------------------------
def _new_app(client, name):
    return client.post("/api/apps", json={
        "name": name, "repo_url": "https://github.com/o/r"}).json()["id"]


def test_background_endpoint_reports_redis_and_cron(client, env):
    app_id = _new_app(client, "bgapp")
    with env["db"].session() as s:
        s.add(AppRedis(app_id=app_id, username="app-bgapp",
                       password_encrypted=env["crypto"].encrypt("pw")))
        s.add(CronJob(app_id=app_id, name="nightly", schedule="0 2 * * *", command="run"))
        s.commit()
    bg = client.get(f"/api/apps/{app_id}/background").json()
    assert bg["redis"] == {"enabled": True, "prefix": "bgapp"}
    assert bg["cron"][0]["name"] == "nightly" and bg["cron"][0]["last_status"] is None


def test_cron_run_now_records_run_and_log(client, env):
    app_id = _new_app(client, "bgapp2")
    with env["db"].session() as s:
        s.add(Deploy(app_id=app_id, ref="main", status="live",
                     commit="deadbeefcafef00dba5eba11c0ffee0011223344"))
        s.add(CronJob(app_id=app_id, name="job", schedule="* * * * *", command="echo hi"))
        s.commit()
        job_id = s.query(CronJob).filter_by(app_id=app_id).first().id
    assert client.post(f"/api/apps/{app_id}/cron/{job_id}/run").status_code == 202
    # run_async=False → launch ran synchronously
    runs = client.get(f"/api/apps/{app_id}/cron/{job_id}/runs").json()
    assert len(runs) == 1 and runs[0]["status"] == "success"
    log = client.get(f"/api/apps/{app_id}/cron/{job_id}/runs/{runs[0]['id']}/log").json()
    assert log["status"] == "success"
    assert env["docker"].jobs[0]["command"] == "echo hi"


def test_worker_logs_endpoint(client):
    app_id = _new_app(client, "bgapp3")
    logs = client.get(f"/api/apps/{app_id}/workers/events/logs").json()
    assert "logs" in logs


def test_cron_run_log_404_for_foreign_run(client, env):
    a1 = _new_app(client, "bgone")
    a2 = _new_app(client, "bgtwo")
    with env["db"].session() as s:
        s.add(CronJob(app_id=a1, name="j", schedule="* * * * *", command="c"))
        s.commit()
        job_id = s.query(CronJob).filter_by(app_id=a1).first().id
    # job belongs to a1, not a2
    assert client.get(f"/api/apps/{a2}/cron/{job_id}/runs").status_code == 404


def test_delete_app_drops_cron_and_redis(client, env):
    app_id = _new_app(client, "bgdel")
    with env["db"].session() as s:
        s.add(AppRedis(app_id=app_id, username="app-bgdel",
                       password_encrypted=env["crypto"].encrypt("pw")))
        s.add(CronJob(app_id=app_id, name="j", schedule="* * * * *", command="c"))
        s.commit()
    assert client.delete(f"/api/apps/{app_id}").status_code == 204
    with env["db"].session() as s:
        assert s.get(AppRedis, app_id) is None
        assert s.query(CronJob).filter_by(app_id=app_id).count() == 0
    assert "app-bgdel" in env["redis_admin"].deleted


# --- _DeployLog batching (#67) ------------------------------------------------
def _mk_deploy(db, app_id):
    with db.session() as s:
        d = Deploy(app_id=app_id, ref="main", status="pending")
        s.add(d)
        s.commit()
        return d.id


def _log(db, deploy_id):
    with db.session() as s:
        return s.get(Deploy, deploy_id).log or ""


def test_deploy_log_buffers_lines_and_flushes_at_threshold(env):
    did = _mk_deploy(env["db"], _make_app(env["db"]))
    dlog = _DeployLog(env["db"], did)
    dlog.emit("first")
    assert _log(env["db"], did) == ""          # buffered — no UPDATE per line
    for i in range(_DeployLog.FLUSH_LINES - 1):  # cross the line threshold
        dlog.emit(f"line-{i:02d}")
    log = _log(env["db"], did)
    assert log.index("first") < log.index("line-00") < log.index("line-23")


def test_deploy_log_status_change_flushes_immediately(env):
    did = _mk_deploy(env["db"], _make_app(env["db"]))
    dlog = _DeployLog(env["db"], did)
    dlog.emit("prep")
    dlog.emit("building image", status="building")   # status must never lag
    with env["db"].session() as s:
        row = s.get(Deploy, did)
    assert row.status == "building"
    assert row.log.index("prep") < row.log.index("building image")


def test_deploy_log_explicit_flush_drains_buffer(env):
    did = _mk_deploy(env["db"], _make_app(env["db"]))
    dlog = _DeployLog(env["db"], did)
    dlog.emit("tail")
    dlog.flush()
    assert "tail" in _log(env["db"], did)
    dlog.flush()                                     # empty flush is a no-op
    assert _log(env["db"], did).count("tail") == 1


class _CrashingDocker(FakeDocker):
    """Build output carries a known hint signature, then the swarm deploy dies
    mid-stream — exercises the except (status flush) + finally (tail flush)."""

    def image_build(self, tag, context_dir, build_args=None, dockerfile=None, flags=()):
        yield "Failed to collect page data"          # triggers a build hint

    def deploy(self, stack, stack_dict):
        yield "half-deployed"
        raise RuntimeError("boom mid-deploy")


def test_deploy_log_crash_flushes_buffered_lines_in_order(env):
    app_id = _make_app(env["db"])
    deployer = Deployer(settings=env["settings"], docker=_CrashingDocker(),
                        crypto=env["crypto"], cloner=make_fake_cloner(BG_MANIFEST),
                        redis_admin=env["redis_admin"])
    did = _mk_deploy(env["db"], app_id)
    deployer.run_deploy(env["db"], did)
    with env["db"].session() as s:
        row = s.get(Deploy, did)
    assert row.status == "failed"
    # The pre-crash buffered line lands before FAILED (one ordered chunk), and
    # the hint emitted AFTER the failed-status flush lands too — the finally
    # drains the tail, so a crashed build still shows its last lines.
    assert row.log.index("half-deployed") < row.log.index("FAILED: boom mid-deploy")
    assert row.log.index("FAILED:") < row.log.index("Hint:")


# --- notify.on_failure webhook (#61) -----------------------------------------
NOTIFY_MANIFEST = """
name: bg
runtime: python
start: uvicorn app:app
port: 8000
notify:
  on_failure: https://hooks.example.com/deploy
"""


def test_manifest_notify_on_failure_valid():
    from koyracloud.manifest import parse_manifest
    m = parse_manifest(NOTIFY_MANIFEST)
    assert m.notify is not None
    assert m.notify.on_failure == "https://hooks.example.com/deploy"


def test_manifest_notify_rejects_non_http_scheme():
    from koyracloud.manifest import parse_manifest
    with pytest.raises(ValueError):
        parse_manifest("name: bg\nstart: y\nport: 8000\n"
                       "notify:\n  on_failure: ftp://hooks.example.com/deploy\n")


def test_deploy_failure_posts_notify_webhook(env, monkeypatch):
    import koyracloud.deployer as dep_mod
    posted = {}
    monkeypatch.setattr(dep_mod.httpx, "post",
                        lambda url, json=None, timeout=None: posted.update(
                            url=url, json=json, timeout=timeout) or httpx.Response(200))

    app_id = _make_app(env["db"])
    deployer = Deployer(settings=env["settings"], docker=_CrashingDocker(),
                        crypto=env["crypto"], cloner=make_fake_cloner(NOTIFY_MANIFEST),
                        redis_admin=env["redis_admin"])
    did = _mk_deploy(env["db"], app_id)
    deployer.run_deploy(env["db"], did)

    with env["db"].session() as s:
        assert s.get(Deploy, did).status == "failed"
    assert posted["url"] == "https://hooks.example.com/deploy"
    assert posted["timeout"] == 10
    body = posted["json"]
    assert body["app"] == "bg" and body["deploy_id"] == did
    assert body["status"] == "failed"
    assert "boom mid-deploy" in body["error"]
    assert "half-deployed" in body["log_tail"]  # last ~50 log lines
    with env["db"].session() as s:
        assert "notify.on_failure delivered to hooks.example.com" in s.get(Deploy, did).log
    assert deployer.alerts.failed["webhook"] == 0


@pytest.mark.parametrize("answer,why", [
    (httpx.Response(404), "HTTP 404"), (httpx.ConnectTimeout("x"), "ConnectTimeout")])
def test_lost_failure_webhook_is_in_the_deploy_log(env, monkeypatch, capsys, answer, why):
    import koyracloud.deployer as dep_mod

    def post(url, **_):
        if isinstance(answer, Exception):
            raise answer
        return answer
    monkeypatch.setattr(dep_mod.httpx, "post", post)
    manifest = NOTIFY_MANIFEST.replace("example.com/deploy", "example.com/T0/s3cret-path")
    app_id = _make_app(env["db"])
    deployer = Deployer(settings=env["settings"], docker=_CrashingDocker(),
                        crypto=env["crypto"], cloner=make_fake_cloner(manifest),
                        redis_admin=env["redis_admin"])
    did = _mk_deploy(env["db"], app_id)
    deployer.run_deploy(env["db"], did)
    with env["db"].session() as s:
        d = s.get(Deploy, did)
        assert d.status == "failed" and d.finished_at
        assert "NOT delivered to hooks.example.com." in d.log and why not in d.log
        assert "s3cret-path" not in d.log       # the path of a chat webhook is its password
    err = capsys.readouterr().err
    assert why in err and "s3cret-path" not in err
    assert deployer.alerts.failed["webhook"] == 1


def test_deploy_failure_no_webhook_without_notify(env, monkeypatch):
    import koyracloud.deployer as dep_mod
    calls = []
    monkeypatch.setattr(dep_mod.httpx, "post",
                        lambda *a, **k: calls.append(a))
    app_id = _make_app(env["db"])
    deployer = Deployer(settings=env["settings"], docker=_CrashingDocker(),
                        crypto=env["crypto"], cloner=make_fake_cloner(BG_MANIFEST),
                        redis_admin=env["redis_admin"])
    did = _mk_deploy(env["db"], app_id)
    deployer.run_deploy(env["db"], did)
    assert calls == []  # BG_MANIFEST has no notify block


# --- startup sweep of orphaned deploys (#148) -------------------------------
def _add_deploy(db, app_id, status, age_s=60, ref="main", log=""):
    with db.session() as s:
        d = Deploy(app_id=app_id, ref=ref, status=status, log=log,
                   created_at=_now() - dt.timedelta(seconds=age_s))
        s.add(d)
        s.commit()
        return d.id


def _sweep(db, build_timeout=1800):
    from koyracloud.deployer import fail_orphaned_deploys, snapshot_active_deploys
    snap = snapshot_active_deploys(db, _now())
    return fail_orphaned_deploys(db, build_timeout, snap)


def test_sweep_fails_orphans_and_resumes_auto_deploy_once(env):
    db = env["db"]
    a = _make_app(db, "auto")
    b = _make_app(db, "manual")
    with db.session() as s:
        s.get(App, a).auto_deploy = True
        s.commit()
    o1 = _add_deploy(db, a, "building")
    o2 = _add_deploy(db, a, "pending")
    ob = _add_deploy(db, b, "deploying")
    live = _add_deploy(db, b, "live")
    assert _sweep(db) == [(a, "main", False, "")]
    with db.session() as s:
        for i in (o1, o2, ob):
            d = s.get(Deploy, i)
            assert d.status == "failed" and d.finished_at is not None
            assert "control plane restarted during the build" in d.log
        assert s.get(Deploy, live).status == "live"


def test_sweep_does_not_resume_old_or_superseded_orphans(env):
    db = env["db"]
    a = _make_app(db, "auto")
    c = _make_app(db, "superseded")
    with db.session() as s:
        s.get(App, a).auto_deploy = True
        s.get(App, c).auto_deploy = True
        s.commit()
    _add_deploy(db, a, "building", age_s=7200)
    _add_deploy(db, c, "building")
    _add_deploy(db, c, "live", age_s=10)
    assert _sweep(db) == []


def test_sweep_skips_rows_created_after_process_start(env):
    from koyracloud.deployer import snapshot_active_deploys
    db = env["db"]
    a = _make_app(db)
    old = _add_deploy(db, a, "building", age_s=60)
    new = _add_deploy(db, a, "building", age_s=-60)   # created "after" start
    assert set(snapshot_active_deploys(db, _now())) == {old}
    assert new not in snapshot_active_deploys(db, _now())


def test_sweep_leaves_deploy_whose_log_is_still_growing(env):
    from koyracloud.deployer import fail_orphaned_deploys, snapshot_active_deploys
    db = env["db"]
    a = _make_app(db)
    with db.session() as s:
        s.get(App, a).auto_deploy = True
        s.commit()
    dead = _add_deploy(db, a, "building", log="step 1\n")
    live = _add_deploy(db, a, "building", log="step 1\n")
    snap = snapshot_active_deploys(db, _now())
    with db.session() as s:   # another process keeps writing one of them
        s.get(Deploy, live).log += "step 2\n"
        s.commit()
    resumed = fail_orphaned_deploys(db, 1800, snap)
    with db.session() as s:
        assert s.get(Deploy, live).status == "building"
        assert s.get(Deploy, live).finished_at is None
        assert s.get(Deploy, dead).status == "failed"
    assert resumed == []   # the still-running deploy is a later one for the app


def test_is_in_flight_respects_build_timeout(env):
    from koyracloud.deployer import is_in_flight
    db = env["db"]
    a = _make_app(db)
    fresh = _add_deploy(db, a, "building", age_s=60)
    stale = _add_deploy(db, a, "building", age_s=7200)
    done = _add_deploy(db, a, "live", age_s=10)
    with db.session() as s:
        assert is_in_flight(s.get(Deploy, fresh), 1800)
        assert not is_in_flight(s.get(Deploy, stale), 1800)
        assert not is_in_flight(s.get(Deploy, done), 1800)


def test_deploy_refuses_more_copies_of_a_pinned_app(env):
    """A pinned app keeps state on one node: more than one copy fails the deploy."""
    with env["db"].session() as s:
        app = App(name="pinned2", repo_url="https://github.com/o/r", branch="main",
                  owner_login="tester", subdomain_token="pin456")
        s.add(app)
        s.flush()
        s.add(AppPin(app_id=app.id))
        dep = Deploy(app_id=app.id, ref="main", status="pending")
        s.add(dep)
        s.commit()
        deploy_id = dep.id

    deployer = Deployer(settings=env["settings"], docker=env["docker"],
                        crypto=env["crypto"],
                        cloner=make_fake_cloner("name: pinned2\nruntime: python\n"
                                                "start: uvicorn app:app\nport: 8000\n"
                                                "replicas: 2\n"),
                        redis_admin=env["redis_admin"])
    deployer.run_deploy(env["db"], deploy_id)

    with env["db"].session() as s:
        d = s.get(Deploy, deploy_id)
        assert d.status == "failed"
        assert "replicas: 2 on a pinned app" in d.log
    assert not any(name == "koyra-pinned2" for name, _ in env["docker"].deployed)
    assert not any("pinned2" in tag for tag, *_ in env["docker"].builds)  # refused before the build


def test_deploy_warns_when_the_instance_places_every_app_on_one_node(env):
    from dataclasses import replace
    _, deploy_id = _new_app_deploy(env, "spread")
    deployer = Deployer(settings=replace(env["settings"], app_node="baa"),
                        docker=env["docker"], crypto=env["crypto"],
                        cloner=make_fake_cloner("name: spread\nruntime: python\n"
                                                "start: uvicorn app:app\nport: 8000\n"
                                                "replicas: 2\n"),
                        redis_admin=env["redis_admin"])
    deployer.run_deploy(env["db"], deploy_id)
    with env["db"].session() as s:
        d = s.get(Deploy, deploy_id)
        assert d.status == "live"
        assert "placed on node baa, so all 2 copies run there" in d.log
    _, stack = env["docker"].deployed[-1]
    assert stack["services"]["spread"]["deploy"]["replicas"] == 2


def _new_app_deploy(env, name):
    with env["db"].session() as s:
        app = App(name=name, repo_url="https://github.com/o/r", branch="main",
                  owner_login="tester", subdomain_token=f"{name}789")
        s.add(app)
        s.flush()
        dep = Deploy(app_id=app.id, ref="main", status="pending")
        s.add(dep)
        s.commit()
        return app.id, dep.id


def test_old_database_gets_the_cron_alert_mark(env):
    from sqlalchemy import text
    db = env["db"]
    jid = _add_cron(db, _make_app(db, live=True))
    with db.engine.begin() as c:
        c.execute(text("ALTER TABLE cron_jobs DROP COLUMN alerted"))
    db._migrate()
    db._migrate()
    with db.session() as s:
        assert s.get(CronJob, jid).alerted is False


def _local_app(env, name, pin="node1"):
    with env["db"].session() as s:
        app = App(name=name, repo_url="https://github.com/o/r", branch="main",
                  owner_login="tester", subdomain_token=f"tok{name}")
        s.add(app)
        s.flush()
        if pin is not None:
            s.add(AppPin(app_id=app.id, node=pin))
        s.commit()
        return app.id


def _local_deploy(env, nfs, app_id, dirs="persist_local: [data]\n", **settings):
    """Deploys; returns the status, the log and the stack (None if nothing was deployed)."""
    with env["db"].session() as s:
        name = s.get(App, app_id).name
        dep = Deploy(app_id=app_id, ref="main", status="pending")
        s.add(dep)
        s.commit()
        deploy_id = dep.id
    before = len(env["docker"].deployed)
    Deployer(settings=replace(env["settings"], **{"nfs_base": str(nfs), "nfs_server": "nas", **settings}),
             docker=env["docker"], crypto=env["crypto"],
             cloner=make_fake_cloner(f"name: {name}\nruntime: python\nstart: run\nport: 8000\n{dirs}"),
             redis_admin=env["redis_admin"]).run_deploy(env["db"], deploy_id)
    new = env["docker"].deployed[before:]
    with env["db"].session() as s:
        d = s.get(Deploy, deploy_id)
        return d.status, d.log, new[-1][1] if new else None


def _set_pin(env, app_id, node):
    with env["db"].session() as s:
        s.query(AppPin).filter_by(app_id=app_id).delete()
        if node is not None:
            s.add(AppPin(app_id=app_id, node=node))
        s.commit()


def test_persist_local_is_a_plain_volume_on_the_pinned_node(env, tmp_path):
    status, log, stack = _local_deploy(env, tmp_path, _local_app(env, "lp1"), (
        "persist: [uploads]\npersist_local: [data]\nworkers:\n  - {name: w, start: python w.py}\n"))
    assert status == "live", log
    # Named after the app's token: a later app called lp1 must not open it.
    assert stack["volumes"]["koyra-local-toklp1-data"] == {"driver": "local"}
    assert stack["volumes"]["koyra-lp1-uploads"]["driver_opts"]["type"] == "nfs"
    assert len(stack["services"]) == 2
    for service in stack["services"].values():
        assert "koyra-local-toklp1-data:/app/data" in service["volumes"]
        assert service["deploy"]["placement"]["constraints"] == ["node.hostname == node1"]


def test_persist_local_needs_a_known_node(env, tmp_path, monkeypatch):
    status, log, stack = _local_deploy(env, tmp_path, _local_app(env, "lp2", pin=None))
    assert (status, stack) == ("failed", None) and "Pin to node" in log
    monkeypatch.setattr(Deployer, "_service_node", lambda self, name: "")   # new, or docker is down
    status, log, stack = _local_deploy(env, tmp_path, _local_app(env, "lp3", pin=""))
    assert (status, stack) == ("failed", None) and "cannot tell where" in log


def test_persist_local_stays_with_its_data(env, tmp_path, monkeypatch):
    app_id = _local_app(env, "lp4")
    assert _local_deploy(env, tmp_path, app_id)[0] == "live"
    # Unpinned on an instance that puts every app on another node.
    _set_pin(env, app_id, None)
    status, log, stack = _local_deploy(env, tmp_path, app_id, app_node="node2")
    assert (status, stack) == ("failed", None) and "on the disk of node node1" in log
    # Pinned again while docker cannot say where it runs: back to node1, never elsewhere.
    _set_pin(env, app_id, "")
    monkeypatch.setattr(Deployer, "_service_node", lambda self, name: "")
    status, log, stack = _local_deploy(env, tmp_path, app_id)
    assert status == "live", log
    assert stack["services"]["lp4"]["deploy"]["placement"]["constraints"] == ["node.hostname == node1"]


def test_data_on_a_node_is_never_dropped_by_a_deploy(client, env, tmp_path):
    app_id, nfs = _local_app(env, "lp5", pin=""), tmp_path / "lp5"
    (nfs / "data").mkdir(parents=True)
    (nfs / "data" / "app.db").write_text("x")
    status, log, stack = _local_deploy(env, tmp_path, app_id)
    assert (status, stack) == ("failed", None) and "would start empty" in log
    assert f"device=:{nfs}/data" in log and "src=koyra-lp5_koyra-local-toklp5-data,dst=/to" in log
    with env["db"].session() as s:   # known from now on: the log asks to stop the app
        assert s.get(AppPin, app_id).node == "node1"
    (nfs / "data").rename(nfs / "data.old")
    assert _local_deploy(env, tmp_path, app_id)[0] == "live"
    assert client.get(f"/api/apps/{app_id}").json()["local_dirs"] == ["data"]

    (nfs / "data").mkdir(exist_ok=True)
    (nfs / "data" / "app.db").write_text("old")   # node1 has the current files, so no matter
    assert _local_deploy(env, tmp_path, app_id)[0] == "live"
    for dirs in ("persist: [data]\n", "persist: [data/db]\n", "persist_local: [other]\n", ""):
        status, log, stack = _local_deploy(env, tmp_path, app_id, dirs)
        assert (status, stack) == ("failed", None) and "press Forget" in log, dirs
    token = client.post("/api/tokens", json={"name": "ci", "scope": "admin"}).json()["token"]
    assert client.delete(f"/api/apps/{app_id}/local-data",
                         headers={"Authorization": f"Bearer {token}"}).status_code == 403
    with env["deployer"].exclusive(app_id):
        assert client.delete(f"/api/apps/{app_id}/local-data").status_code == 409
    assert client.delete(f"/api/apps/{app_id}/local-data").status_code == 204
    with env["db"].session() as s:
        assert s.get(AppPin, app_id).node == ""   # may start on another node now
    assert client.delete(f"/api/apps/{app_id}/local-data").status_code == 404
    assert _local_deploy(env, tmp_path, app_id, "persist: [data]\n")[0] == "live"


def test_persist_local_is_refused_without_an_nfs_server(env, tmp_path):
    status, log, stack = _local_deploy(env, tmp_path, _local_app(env, "lp7"), nfs_server="")
    assert (status, stack) == ("failed", None) and "Use persist" in log


def test_deleting_an_app_forgets_where_its_data_was(client, env):
    app_id = _local_app(env, "lp6")
    with env["db"].session() as s:   # ids can be given out again
        s.add(AppLocalData(app_id=app_id, node="node1", dirs='["data"]'))
        s.commit()
    assert client.delete(f"/api/apps/{app_id}").status_code == 204
    with env["db"].session() as s:
        assert s.get(AppLocalData, app_id) is None


@pytest.mark.parametrize("line", ["persist_local: [/data]", "persist_local: [..]", "persist_local: [a/b]", "persist_local: [donnée]",
                                  "persist_local: [a, a]", "persist: [data]\npersist_local: [data]",
                                  "persist: [./data/]\npersist_local: [data]"])
def test_persist_local_refuses_bad_directories(line):
    with pytest.raises(ValueError, match="persist_local"):
        parse_manifest(f"name: x\nstart: run\n{line}\n")
