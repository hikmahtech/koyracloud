"""Unknown is not "offline", and a probe must check what it vouches for
(#91, #100, #86)."""
import dataclasses
import subprocess
import types

import httpx
import pytest
from conftest import FakeDocker
from fastapi.testclient import TestClient

from koyracloud import docker_ctl, monitor
from koyracloud.app import create_app
from koyracloud.cloudflare import Cloudflare
from koyracloud.docker_ctl import CLIDockerControl, DockerUnavailable
from koyracloud.models import CronJob, Deploy, Domain, DomainCert


def _down(*a, **k):
    raise DockerUnavailable("docker did not answer: Cannot connect to the Docker daemon")


@pytest.fixture
def app_id(client):
    return client.post("/api/apps", json={"name": "shop", "repo_url": "https://github.com/acme/shop"}).json()["id"]


def _add(env, *rows):
    with env["db"].session() as s:
        s.add_all(rows)
        s.commit()


# ----- docker ---------------------------------------------------------------
def test_a_failed_docker_call_is_not_an_empty_answer(monkeypatch):
    d = CLIDockerControl()

    def answer(code, out="", err=""):
        monkeypatch.setattr(docker_ctl.subprocess, "run",
                            lambda *a, **k: types.SimpleNamespace(returncode=code, stdout=out, stderr=err))
    answer(1, err="Cannot connect to the Docker daemon")
    for call in (d.services_overview, d.ping, lambda: d.service_status("x")):
        with pytest.raises(DockerUnavailable, match="Cannot connect"):
            call()
    answer(1, err="no such service: x")
    assert d.service_status("x")["exists"] is False
    answer(0, "a_a\t1/1\n")
    assert d.services_overview() == {"a_a": {"running": 1, "desired": 1}}   # the failure was not cached

    def hang(*a, **k):
        raise subprocess.TimeoutExpired("docker", 15)
    monkeypatch.setattr(docker_ctl.subprocess, "run", hang)
    with pytest.raises(DockerUnavailable, match="in 15 s"):
        d.service_status("x")
    d.ping()       # slow is not broken


def test_a_job_that_times_out_keeps_its_error_output(tmp_path):
    fake = tmp_path / "docker"
    fake.write_text('#!/bin/sh\n[ "$1" = rm ] && exit 0\necho out; echo "redis: WRONGPASS" >&2\nexec sleep 30\n')
    fake.chmod(0o755)
    with pytest.raises(TimeoutError, match="out\nredis: WRONGPASS"):
        CLIDockerControl(str(fake)).run_job("j", "img", "cmd", timeout=1)


def test_a_deploy_waits_while_docker_does_not_answer(client, env, app_id):
    real, calls = env["docker"].service_status, []

    def flaky(service):
        calls.append(service)
        return _down() if len(calls) == 1 else real(service)
    env["docker"].service_status = flaky
    did = client.post(f"/api/apps/{app_id}/deploys", json={}).json()["id"]
    got = client.get(f"/api/deploys/{did}/log").json()
    assert got["status"] == "live" and "still waiting" in got["log"]


# ----- the API ----------------------------------------------------------------
def test_status_is_unknown_when_docker_does_not_answer(client, env, app_id):
    env["docker"].services_overview = env["docker"].service_status = _down
    for path in ("/api/apps/status", f"/api/apps/{app_id}/status"):
        r = client.get(path)
        assert r.status_code == 503 and "unknown" in r.json()["detail"]
        assert "daemon" not in r.text
    r = client.get(f"/api/apps/{app_id}/background")
    assert r.status_code == 200 and r.json()["workers_unknown"] is True


def test_a_cron_job_says_that_it_waits_for_a_deploy(client, env, app_id):
    _add(env, CronJob(app_id=app_id, name="j", schedule="* * * * *", command="c"))

    def waiting():
        return client.get(f"/api/apps/{app_id}/background").json()["cron"][0]["waiting_for_deploy"]
    assert waiting() is True
    _add(env, Deploy(app_id=app_id, ref="main", status="live", commit="deadbeef" * 5))
    assert waiting() is False


# ----- health -------------------------------------------------------------------
def test_health_needs_docker_and_the_database_once(env, monkeypatch):
    def start(docker):
        return TestClient(create_app(settings=env["settings"], db=env["db"], docker=docker,
                                     deployer=env["deployer"], run_async=False))
    broken = FakeDocker()
    broken.ping = _down
    assert start(broken).get("/api/health").status_code == 503

    docker = FakeDocker()
    client = start(docker)
    docker.ping = docker.services_overview = _down    # later trouble must not restart us
    monkeypatch.setattr(env["db"], "session", _down)
    assert client.get("/api/health").status_code == 200


def test_a_deploy_that_cannot_see_the_result_says_so(client, env, app_id):
    env["docker"].service_status = _down
    object.__setattr__(env["deployer"].settings, "deploy_converge_timeout", 0)
    did = client.post(f"/api/apps/{app_id}/deploys", json={}).json()["id"]
    got = client.get(f"/api/deploys/{did}/log").json()
    assert got["status"] == "failed" and "cannot tell whether" in got["log"]
    assert "not scheduled" not in got["log"]


def test_an_app_without_a_service_is_down(client, env, app_id):
    _add(env, Deploy(app_id=app_id, ref="main", status="live", commit="deadbeef" * 5))

    def sweep(services):
        return monitor.check_once(env["db"], lambda url: True, services=services, down_threshold=1)
    assert sweep(lambda: {"koyra-shop_shop": {}}) == []
    assert sweep(lambda: {}) == [(app_id, "down")]
    assert sweep(_down) == [(app_id, "up")]       # docker gives no answer: go by the probe


# ----- Cloudflare -----------------------------------------------------------------
def _cloudflare_client(env, answer):
    settings = dataclasses.replace(env["settings"], cloudflare_api_token="cf-tok", cloudflare_zone_id="zone1")
    cf = Cloudflare(settings, client=httpx.Client(transport=httpx.MockTransport(answer)))
    return TestClient(create_app(settings=settings, db=env["db"], docker=env["docker"],
                                 deployer=env["deployer"], cloudflare=cf, run_async=False))


def test_a_refused_domain_says_so_and_is_logged(client, env, app_id, capsys):
    def refuse(request):
        return httpx.Response(403, json={"success": False, "errors": [{"code": 9109, "message": "no SSL scope"}]})
    c = _cloudflare_client(env, refuse)
    d = c.post(f"/api/apps/{app_id}/domains", json={"host": "www.example.org"}).json()
    assert "not registered with Cloudflare" in d["problem"] and d["dns_ok"] is None and d["records"] == []
    out = capsys.readouterr().out
    assert "[koyra:cf] POST /zones/<zone>/custom_hostnames failed: HTTP 403 9109 no SSL scope" in out
    assert "cf-tok" not in out and "zone1" not in out
    r = c.post(f"/api/apps/{app_id}/domains/{d['id']}/verify")
    assert r.status_code == 503 and "did not register" in r.json()["detail"]


def test_a_missing_certificate_record_and_a_failed_check_are_reported(client, env, app_id):
    def unreachable(request):
        raise httpx.ConnectError("no route")
    c = _cloudflare_client(env, unreachable)
    with env["db"].session() as s:
        d = Domain(app_id=app_id, host="www.example.org")
        d.cert = DomainCert(cf_hostname_id="h1", ssl_status="pending_validation", ownership_status="active")
        s.add(d)
        s.commit()
        did = d.id
    got = next(x for x in c.get(f"/api/apps/{app_id}/domains").json() if x["id"] == did)
    assert "certificate is missing" in got["problem"] and len(got["records"]) == 1
    assert c.post(f"/api/apps/{app_id}/domains/{did}/verify").status_code == 503
