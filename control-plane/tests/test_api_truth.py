"""The API must not report success for work it did not do (#98, #99)."""
import threading

import pytest
from conftest import make_fake_cloner

from koyracloud.app import WEB_DIST
from koyracloud.models import CronJob, CronRun, Deploy, EnvVar, Secret


@pytest.fixture
def app_id(client):
    return client.post("/api/apps", json={"name": "shop", "repo_url": "https://github.com/acme/shop"}).json()["id"]


def _add(env, *rows):
    with env["db"].session() as s:
        s.add_all(rows)
        s.commit()
        return [r.id for r in rows]


def test_an_app_that_could_not_be_stopped_is_not_deleted(client, env, app_id):
    def broken(stack):
        yield "removing"
        raise RuntimeError("`docker stack` exited 1")
    works, env["docker"].remove = env["docker"].remove, broken
    r = client.delete(f"/api/apps/{app_id}")
    assert r.status_code == 503 and "was not deleted" in r.json()["detail"]
    assert client.get(f"/api/apps/{app_id}").status_code == 200
    env["docker"].remove = works
    assert client.delete(f"/api/apps/{app_id}").status_code == 204
    assert env["docker"].removed == ["koyra-shop"]
    assert client.get(f"/api/apps/{app_id}").status_code == 404


def test_an_app_is_not_deleted_during_a_deploy(client, env, app_id):
    with env["deployer"].exclusive(app_id):       # what a running deploy holds
        assert client.delete(f"/api/apps/{app_id}").status_code == 409
    assert env["docker"].removed == []
    _add(env, Deploy(app_id=app_id, ref="main", status="pending"))   # its thread is dead
    assert client.delete(f"/api/apps/{app_id}").status_code == 204


def test_a_deploy_cannot_start_while_the_app_is_removed(client, env, app_id):
    waiting = []

    def remove(stack):
        [did] = _add(env, Deploy(app_id=app_id, ref="main", status="pending"))
        waiting.append(threading.Thread(target=env["deployer"].run_deploy, args=(env["db"], did)))
        waiting[0].start()
        waiting[0].join(0.3)
        assert waiting[0].is_alive()
        yield "removed"
    env["docker"].remove = remove
    assert client.delete(f"/api/apps/{app_id}").status_code == 204
    waiting[0].join(5)
    assert not waiting[0].is_alive() and env["docker"].deployed == []


def test_a_deploy_with_an_unreadable_secret_fails(client, env, app_id):
    _add(env, Secret(app_id=app_id, key="K", value_encrypted="not-a-token"))
    did = client.post(f"/api/apps/{app_id}/deploys", json={}).json()["id"]
    got = client.get(f"/api/deploys/{did}/log").json()
    assert got["status"] == "failed" and "secret" in got["log"]


def test_saving_a_secret_replaces_an_old_untrimmed_one(client, env, app_id):
    _add(env, Secret(app_id=app_id, key="K ", value_encrypted=env["crypto"].encrypt("old")))
    client.put(f"/api/apps/{app_id}/secrets", json={"key": "K", "value": "new"})
    assert client.get(f"/api/apps/{app_id}/secrets").json() == ["K"]


def test_a_repo_dockerfile_keeps_its_own_arg_names(client, env, app_id):
    text = "name: shop\nport: 80\nruntime: dockerfile\ndockerfile: Dockerfile\n"

    def cloner(repo_url, ref, token, dest):
        commit = make_fake_cloner(text)(repo_url, ref, token, dest)
        (dest / "Dockerfile").write_text("FROM scratch\nARG app-version\n")
        return commit
    env["deployer"].cloner = cloner
    _add(env, EnvVar(app_id=app_id, key="app-version", value="1"), EnvVar(app_id=app_id, key="A ", value="2"))
    client.post(f"/api/apps/{app_id}/deploys", json={})
    args = env["docker"].builds[0][2]
    assert args["app-version"] == "1" and "A " not in args


def test_removing_what_is_not_there_is_404(client, app_id):
    client.put(f"/api/apps/{app_id}/secrets", json={"key": "API_KEY", "value": "x"})
    client.post("/api/allowed-users", json={"login": "octocat"})
    for path in (f"/api/apps/{app_id}/secrets/api_key", "/api/allowed-users/octocatt",
                 f"/api/apps/{app_id}/members/octocatt"):
        assert client.delete(path).status_code == 404, path
    assert client.delete(f"/api/apps/{app_id}/secrets/API_KEY").status_code == 204
    assert client.delete("/api/allowed-users/octocat").status_code == 204


def test_run_now_says_when_there_is_nothing_to_run(client, env, app_id):
    [job] = _add(env, CronJob(app_id=app_id, name="j", schedule="0 2 * * *", command="c"))
    r = client.post(f"/api/apps/{app_id}/cron/{job}/run")
    assert r.status_code == 409 and "no live deploy" in r.json()["detail"]
    _add(env, Deploy(app_id=app_id, ref="main", status="live", commit="deadbeef" * 5))
    run_id = client.post(f"/api/apps/{app_id}/cron/{job}/run").json()["run_id"]
    assert client.get(f"/api/apps/{app_id}/cron/{job}/runs").json()[0]["id"] == run_id


def test_a_secret_that_cannot_be_decrypted_is_a_failed_run(client, env, app_id):
    [job, *_] = _add(env, CronJob(app_id=app_id, name="j", schedule="0 2 * * *", command="c"),
                     Deploy(app_id=app_id, ref="main", status="live", commit="deadbeef" * 5),
                     Secret(app_id=app_id, key="K", value_encrypted="not-a-token"))
    run_id = client.post(f"/api/apps/{app_id}/cron/{job}/run").json()["run_id"]
    with env["db"].session() as s:
        run = s.get(CronRun, run_id)
        assert run.status == "failed" and "could not decrypt" in run.log
    assert env["docker"].jobs == []


def test_analytics_needs_a_real_answer(client, app_id):
    url = f"/api/apps/{app_id}/analytics"
    assert client.put(url, json={"enable": False}).status_code == 422
    assert client.put(url, json={"enabled": "false"}).status_code == 204
    assert client.get(url).json()["enabled"] is False


def test_env_names_are_trimmed_and_distinct(client, app_id):
    url = f"/api/apps/{app_id}/env"
    assert client.put(url, json=[{"key": "VITE_URL ", "value": " v "}]).json() == [{"key": "VITE_URL", "value": " v "}]
    for bad in ([{"key": " ", "value": "x"}], [{"key": "A", "value": "1"}, {"key": "A ", "value": "2"}]):
        assert client.put(url, json=bad).status_code == 422
    assert [e["key"] for e in client.get(url).json()] == ["VITE_URL"]   # a refused list changes nothing


def test_a_deploy_names_missing_secrets_and_bad_build_names(client, env, app_id):
    with env["db"].session() as s:     # saved before names were trimmed
        s.add(EnvVar(app_id=app_id, key="VITE_URL ", value="v"))
        s.commit()

    def deploy():
        did = client.post(f"/api/apps/{app_id}/deploys", json={}).json()["id"]
        return client.get(f"/api/deploys/{did}/log").json()["log"]
    log = deploy()
    assert "no value: SECRET_KEY." in log and "'VITE_URL '" in log
    tag, _, args, _ = env["docker"].builds[0]
    assert "VITE_URL " not in args and "CORS_ORIGINS" in args
    client.put(f"/api/apps/{app_id}/secrets", json={"key": "SECRET_KEY", "value": "x"})
    client.put(f"/api/apps/{app_id}/env", json=[])
    log = deploy()
    assert "Warning" not in log and "reusing the image" in log    # the bad name was not in the hash


def test_a_trailing_newline_is_not_a_valid_name(client):
    for body in ({"name": "shop\n"}, {"name": "shop", "branch": "main\n"}):
        r = client.post("/api/apps", json={"repo_url": "https://github.com/acme/shop"} | body)
        assert r.status_code == 422 or r.json()["name"] == "shop" and "\n" not in r.json()["branch"]


@pytest.mark.skipif(not WEB_DIST.is_dir(), reason="web/dist not built")
def test_an_unknown_api_path_is_404(client):
    for path in ("/api", "/api/", "/api/nonexistent", "/api/apps/1/enviroment"):
        r = client.get(path)
        assert r.status_code == 404 and r.headers["content-type"] == "application/json", path
    assert client.get("/apis").status_code == 200
