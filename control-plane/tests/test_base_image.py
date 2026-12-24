"""A newer base image must reach the apps, and a rebuild must be possible (#94)."""
import types

import pytest

from koyracloud import docker_ctl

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
    run.app_id = app_id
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
