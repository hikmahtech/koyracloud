"""A newer base image must reach the apps, and a rebuild must be possible (#94)."""
import types

import pytest
from sqlalchemy import text

from koyracloud import docker_ctl, scheduler
from koyracloud.db import Database
from koyracloud.deployer import LIVE_IMAGE, fail_orphaned_deploys
from koyracloud.models import App, CronJob, Deploy

SHA = "deadbeefcafef00dba5eba11c0ffee0011223344"


@pytest.fixture
def deploy(client, env):
    app_id = client.post("/api/apps", json={"name": "shop", "repo_url": "https://github.com/acme/shop"}).json()["id"]

    def run(**body):
        did = client.post(f"/api/apps/{app_id}/deploys", json=body).json()["id"]
        got = client.get(f"/api/deploys/{did}/log").json()
        assert got["status"] == "live", got["log"]
        image = env["docker"].deployed[-1][1]["services"]["shop"]["image"]
        return image, got["log"], len(env["docker"].builds)
    run.app_id, run.cloner = app_id, env["deployer"].cloner
    return run


def test_a_new_base_image_builds_again(deploy, env):
    env["docker"].base_id = "sha256:aaaaaaaaaaaa1111"
    first, _, builds = deploy()
    assert builds == 1 and first.endswith("-aaaaaaaaaaaa")
    assert deploy()[0::2] == (first, 1)                       # same inputs: reused
    env["docker"].base_id = "sha256:bbbbbbbbbbbb2222"
    second, _, builds = deploy()
    assert builds == 2 and second.endswith("-bbbbbbbbbbbb")


def test_a_redeploy_of_an_old_commit_does_not_build(deploy, env):
    env["docker"].base_id = "sha256:aaaaaaaaaaaa1111"
    first = deploy()[0]
    env["docker"].base_id = "sha256:bbbbbbbbbbbb2222"
    assert deploy(ref=SHA)[0::2] == (first, 1)


def test_a_rebuild_uses_no_cache_and_stays(deploy, env):
    first = deploy()[0]
    second, log, builds = deploy(rebuild=True)
    assert builds == 2 and second.startswith(first + "-r") and "rebuild" in log
    assert env["docker"].build_flags == ("--no-cache",)
    assert deploy()[0::2] == (second, 2)                      # not back to the older image


def test_redeploy_brings_back_the_image_that_ran(deploy, client, env):
    first = deploy()[0]
    deploy(rebuild=True)
    assert deploy()[0] != first
    old = client.get(f"/api/apps/{deploy.app_id}/deploys").json()[-1]["id"]
    client.post(f"/api/apps/{deploy.app_id}/rollback", json={"deploy_id": old})
    assert env["docker"].deployed[-1][1]["services"]["shop"]["image"] == first
    assert len(env["docker"].builds) == 2


def test_an_image_that_never_went_live_is_not_used(deploy, client, env, monkeypatch):
    first = deploy()[0]
    with monkeypatch.context() as m:
        def broken(*a, **k):
            raise RuntimeError("did not converge")
        m.setattr(env["deployer"], "_wait_converged", broken)
        client.post(f"/api/apps/{deploy.app_id}/deploys", json={"rebuild": True})
    assert "-r" in env["docker"].builds[-1][0]
    with env["db"].session() as s:                              # cron runs the live image too
        s.add(CronJob(app_id=deploy.app_id, name="j", schedule="* * * * *", command="c"))
        s.commit()
        job = s.query(CronJob).one().id
    scheduler.launch(env["db"], env["docker"], env["settings"], env["crypto"], job)
    assert env["docker"].jobs[-1]["image"] == first
    assert deploy()[0] == first


def test_a_rebuild_survives_a_restart(deploy, env):
    with env["db"].session() as s:
        s.get(App, deploy.app_id).auto_deploy = True
        d = Deploy(app_id=deploy.app_id, ref="main", status="building", rebuild=True)
        s.add(d)
        s.commit()
        snapshot = {d.id: 0}
    assert fail_orphaned_deploys(env["db"], 1800, snapshot) == [(deploy.app_id, "main", True, "")]


def test_deploys_from_before_the_columns_get_their_image(tmp_path):
    db = Database(f"sqlite:///{tmp_path}/old.db")
    db.create_all()
    with db.engine.begin() as c:
        for col in ("image", "rebuild"):
            c.execute(text(f"ALTER TABLE deploys DROP COLUMN {col}"))
        for app, status, commit, day in ((1, "superseded", SHA, 2), (1, "live", SHA, 4), (1, "failed", SHA, 5),
                                         (2, "live", "0" * 40, 5), (2, "superseded", "", 5)):
            c.execute(text(
                "INSERT INTO deploys (app_id, status, ref, \"commit\", log, created_at, finished_at) "
                f"VALUES ({app}, '{status}', 'main', '{commit}', '', '2026-01-01', '2026-01-0{day} 00:00:00')"))
        for app, tag, day in ((1, "r/a:deadbeefcafe-h1", 1), (1, "r/a:deadbeefcafe-h2", 3),
                              (2, "r/b:deadbeefcafe-h1", 1)):
            c.execute(text("INSERT INTO built_images (app_id, tag, created_at) "
                           f"VALUES ({app}, '{tag}', '2026-01-0{day} 00:00:00')"))
    db.create_all()
    db.create_all()
    with db.session() as s:
        assert [d.image for d in s.query(Deploy).order_by(Deploy.id)] == [
            "r/a:deadbeefcafe-h1", "r/a:deadbeefcafe-h2", "", "", ""]
        assert not any(d.rebuild for d in s.query(Deploy))


def test_a_domain_deploy_does_not_undo_a_rebuild_that_ran_before_it(deploy, env):
    deploy()
    with env["db"].session() as s:                  # queued while the rebuild runs
        d = Deploy(app_id=deploy.app_id, ref="main", status="pending", image=LIVE_IMAGE)
        s.add(d)
        s.commit()
        queued = d.id
    rebuilt = deploy(rebuild=True)[0]
    env["deployer"].run_deploy(env["db"], queued)
    assert env["docker"].deployed[-1][1]["services"]["shop"]["image"] == rebuilt


def test_a_new_domain_keeps_the_running_image(deploy, client, env):
    env["docker"].base_id = "sha256:aaaaaaaaaaaa1111"
    first = deploy()[0]
    env["docker"].base_id = "sha256:bbbbbbbbbbbb2222"
    assert client.post(f"/api/apps/{deploy.app_id}/domains", json={"host": "www.example.org"}).status_code < 300
    web = env["docker"].deployed[-1][1]["services"]["shop"]
    assert "www.example.org" in str(web) and web["image"] == first
    assert len(env["docker"].builds) == 1
    # A new commit is still deployed as itself.
    env["deployer"].cloner = lambda *a: new_commit(*a)
    cloner = deploy.cloner

    def new_commit(*a):
        cloner(*a)
        return "1" * 40
    client.post(f"/api/apps/{deploy.app_id}/domains", json={"host": "two.example.org"})
    assert ":111111111111-" in env["docker"].deployed[-1][1]["services"]["shop"]["image"]


def test_a_failed_pull_is_reported(deploy, env):
    env["docker"].base_id, env["docker"].base_problem = "sha256:aaaaaaaaaaaa1111", "registry-host refused"
    _, log, _ = deploy()
    assert "could not check for a newer base image" in log and "registry-host" not in log


def test_a_public_name_stored_as_a_secret_warns(deploy, client):
    for key in ("VITE_API_KEY", "API_KEY"):
        client.put(f"/api/apps/{deploy.app_id}/secrets", json={"key": key, "value": "hunter2-value"})
    _, log, _ = deploy()
    assert "Warning: VITE_API_KEY: the name says" in log and "hunter2" not in log


def test_image_id(monkeypatch):
    def run(cmd, **k):
        return types.SimpleNamespace(returncode=int("pull" in cmd), stdout="sha256:abc\n", stderr="refused")
    monkeypatch.setattr(docker_ctl.subprocess, "run", run)
    assert docker_ctl.CLIDockerControl().image_id("x") == ("sha256:abc", "refused")
