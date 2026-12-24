"""A locked database must not end a deploy (#123), and a deploy says when the
app has no health check (#144)."""
import pytest
from sqlalchemy import event
from sqlalchemy.exc import OperationalError

from koyracloud import deployer
from koyracloud.config import Settings
from koyracloud.healthcheck_preflight import missing_healthcheck_hint
from koyracloud.manifest import parse_manifest
from koyracloud.models import Deploy
from koyracloud.stack_render import render_stack


@pytest.fixture
def lock(env, monkeypatch):
    """Let the next writes that match fail, as they do when the database is locked."""
    import sqlite3
    monkeypatch.setattr(deployer.time, "sleep", lambda s: None)
    rules, failed = [], []

    @event.listens_for(env["db"].engine, "before_cursor_execute")
    def _fail(conn, cursor, statement, params, context, many):
        for rule in rules:
            if rule[1] and rule[0](statement, str(params)):
                rule[1] -= 1
                failed.append(statement)
                raise sqlite3.OperationalError("database is locked")

    def arm(match, times):
        rules.append([match, times])
        return failed
    return arm


def _deploy(client):
    app_id = client.post("/api/apps", json={"name": "shop", "repo_url": "https://github.com/acme/shop"}).json()["id"]
    did = client.post(f"/api/apps/{app_id}/deploys", json={}).json()["id"]
    return client.get(f"/api/deploys/{did}/log").json()


@pytest.mark.parametrize("match", [
    lambda sql, p: sql.startswith("UPDATE deploys"),
    lambda sql, p: "status = 'live', image" in sql,
    lambda sql, p: "finished_at" in sql and sql.startswith("UPDATE"),
    lambda sql, p: sql.startswith("INSERT INTO built_images"),
])
def test_a_deploy_survives_a_locked_database(client, lock, match):
    failed = lock(match, 3)
    got = _deploy(client)
    assert len(failed) == 3
    assert got["status"] == "live"
    assert got["log"].count("[koyra] deploy #") == 1 and got["log"].count("deploy complete") == 1


def test_a_status_that_was_never_written_does_not_replace_live(client, lock):
    failed = lock(lambda sql, p: "'deploying'" in p, 99)
    got = _deploy(client)
    assert failed and got["status"] == "live"


def test_the_failed_status_is_written_later(client, env, lock):
    def broken(*a, **k):
        raise RuntimeError("boom")
    env["deployer"].cloner = broken
    lock(lambda sql, p: "'failed'" in p, 5)        # more than one round of tries
    got = _deploy(client)
    assert got["status"] == "failed" and got["log"].count("boom") == 1


def test_retry_gives_up(monkeypatch):
    monkeypatch.setattr(deployer.time, "sleep", lambda s: None)
    calls = []

    def write():
        calls.append(1)
        raise OperationalError("x", {}, Exception(problem))
    for problem, tries in (("database is locked", 4), ("database or disk is full", 1)):
        calls.clear()
        with pytest.raises(OperationalError):
            deployer._retry(write)
        assert len(calls) == tries


def test_a_long_lock_does_not_slow_down_every_line(client, env, lock):
    app_id = client.post("/api/apps", json={"name": "slow", "repo_url": "https://github.com/acme/s"}).json()["id"]
    with env["db"].session() as s:
        s.add(Deploy(app_id=app_id, ref="main", status="pending"))
        s.commit()
        did = s.query(Deploy).one().id
    failed = lock(lambda sql, p: sql.startswith("UPDATE deploys"), 6)
    log = deployer._DeployLog(env["db"], did)
    log.emit("start", "building")               # 4 tries
    for i in range(500):
        log.emit(f"line {i}")                   # none: too soon after the lock
    assert len(failed) == 4
    log.flush(last=True)                        # 2 fail, the third works
    with env["db"].session() as s:
        d = s.get(Deploy, did)
        assert d.status == "building" and d.log.count("\n") == 501


def test_workers_do_not_get_the_health_check_of_the_web_image():
    m = parse_manifest("name: x\nruntime: dockerfile\nworkers:\n  - {name: w, start: run}\n")
    services = render_stack(m, app_name="x", image="i", env_overrides={}, secret_values={},
                            settings=Settings())["services"]
    assert "healthcheck" not in services["x"]
    assert [s["healthcheck"] for n, s in services.items() if n != "x"] == [{"disable": True}]


@pytest.mark.parametrize("manifest, dockerfile, fix", [
    ("start: y", "", "healthcheck: /"),
    ("runtime: dockerfile", "FROM node:22-alpine\n# HEALTHCHECK CMD x\n", "HEALTHCHECK line"),
    ("runtime: dockerfile", "FROM a\nHEALTHCHECK CMD x\nFROM b\n", "HEALTHCHECK line"),
    ("runtime: dockerfile", "FROM a\nHEALTHCHECK NONE\n", "HEALTHCHECK line"),
    ("runtime: dockerfile", "FROM a\nhealthcheck --interval=5s CMD x\n", None),
    ("start: y\nhealthcheck: /up", "", None),
    ("runtime: static", "", None),
    ("runtime: go", "", None),
])
def test_missing_healthcheck_hint(manifest, dockerfile, fix):
    hint = missing_healthcheck_hint(parse_manifest(f"name: x\n{manifest}\n"), dockerfile)
    assert (hint is None) if fix is None else (fix in hint)
