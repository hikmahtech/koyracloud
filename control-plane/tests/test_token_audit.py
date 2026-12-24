"""API tokens: rate limits, the audit trail, and hiding known values in logs."""
import base64
import dataclasses
import json
import logging
from urllib.parse import quote

import pytest
from fastapi.testclient import TestClient

from koyracloud import app as app_mod
from koyracloud import audit, auth, docker_ctl, redact
from koyracloud.config import Settings
from koyracloud.crypto import CryptoBox
from koyracloud.models import (ApiToken, ApiTokenEvent, App, AppRedis, CronJob, CronRun, Deploy,
                               EnvVar, Secret)
from koyracloud.ratelimit import RateLimiter

ENV_VALUE = "env/value+31c7 f0?"
PEM = "-----BEGIN KEY-----\nMIIlineone1234\nMIIlinetwo5678\n-----END KEY-----\n"
DB_URL = "postgres://svc:p%40ss-w0rd-77@db:5432/x"
REPO_PASSWORD = "repo-t0ken-55"
REDIS_PASSWORD = "redis-pass-8842"


def _token(scoped, name="reader", scope="read"):
    r = scoped["as_user"]("operator").post("/api/tokens", json={
        "name": name, "scope": scope, "expires_in_days": 30})
    assert r.status_code == 201, r.text
    return r.json()["token"]


def _bearer(scoped, token, ip="192.0.2.1"):
    return TestClient(scoped["app"], headers={"Authorization": f"Bearer {token}",
                                              "cf-connecting-ip": ip})


@pytest.fixture
def seeded(scoped):
    crypto = CryptoBox(scoped["settings"].secret_key)
    with scoped["db"].session() as s:
        a = App(name="app-a", repo_url=f"https://user:{REPO_PASSWORD}@host.example/o/r",
                owner_login="operator", subdomain_token="a")
        s.add(a)
        s.flush()
        d = Deploy(app_id=a.id, status="live", commit="c" * 40)
        job = CronJob(app_id=a.id, name="nightly", schedule="0 0 * * *", command="true")
        s.add_all([
            d, job, EnvVar(app_id=a.id, key="PLAIN", value=ENV_VALUE),
            EnvVar(app_id=a.id, key="PORT", value="8000"),
            Secret(app_id=a.id, key="PEM", value_encrypted=crypto.encrypt(PEM)),
            Secret(app_id=a.id, key="DB", value_encrypted=crypto.encrypt(DB_URL)),
            Secret(app_id=a.id, key="LOST", value_encrypted="not-a-fernet-token"),
            AppRedis(app_id=a.id, username="app-a",
                     password_encrypted=crypto.encrypt(REDIS_PASSWORD))])
        s.flush()
        run = CronRun(cron_job_id=job.id, status="success", exit_code=0)
        s.add(run)
        s.commit()
        return {"app_id": a.id, "deploy_id": d.id, "job_id": job.id, "run_id": run.id,
                "worker": "w"}


# ----- rate limits -----------------------------------------------------------
def test_retry_after_is_the_rest_of_the_window():
    rl = RateLimiter(1, 60)
    assert (rl.retry_after(120.0), rl.retry_after(170.5), rl.retry_after(179.9)) == (60, 9, 1)


def _assert_limited(r, longest):
    assert r.status_code == 429
    assert 1 <= int(r.headers["Retry-After"]) <= longest


@pytest.fixture
def one_window(monkeypatch):
    """Stop the clock the limiter reads, so a test cannot straddle two windows."""
    real = RateLimiter.allow
    monkeypatch.setattr(RateLimiter, "allow",
                        lambda self, key, now=None: real(self, key, 1_000_000.0))


def test_the_limits_are_the_agreed_ones():
    assert (app_mod.SCOPED_CALLS_PER_MINUTE, app_mod.SCOPED_LOG_READS_PER_MINUTE,
            app_mod.SCOPED_LOG_READS_PER_DAY, app_mod.ADMIN_CALLS_PER_MINUTE,
            app_mod.BAD_TOKENS_PER_MINUTE) == (120, 20, 200, 600, 10)
    assert (app_mod.SCOPED_LOG_LINES, app_mod.SCOPED_LOG_CHARS) == (200, 12_000)


def test_every_log_route_a_scoped_token_can_call_counts_as_a_log_read():
    paths = {p for routes in auth.TOKEN_SCOPES.values() for _, p in routes}
    assert {p for p in paths if p.endswith(("/log", "logs"))} == auth.LOG_ROUTES


def test_log_reads_are_limited_per_minute_across_the_log_routes(scoped, seeded, one_window):
    bot, other = _bearer(scoped, _token(scoped)), _bearer(scoped, _token(scoped, "other"))
    urls = [p.format(**seeded) for p in sorted(auth.LOG_ROUTES)]
    for i in range(20):
        assert bot.get(urls[i % 4]).status_code == 200
    for url in urls:
        _assert_limited(bot.get(url), 60)
    assert bot.get("/api/apps").status_code == 200      # other reads still work
    assert other.get(urls[0]).status_code == 200        # and so do other tokens
    boss, op = _bearer(scoped, _token(scoped, "ci", "admin")), scoped["as_user"]("operator")
    for _ in range(25):
        assert boss.get(urls[0]).status_code == op.get(urls[0]).status_code == 200


def test_log_reads_are_limited_per_day(scoped, seeded, monkeypatch):
    bot = _bearer(scoped, _token(scoped))
    url = f"/api/deploys/{seeded['deploy_id']}/log"
    real, clock = RateLimiter.allow, [86400.0 * 20_000]
    monkeypatch.setattr(RateLimiter, "allow", lambda self, key, now=None: real(self, key, clock[0]))
    for _ in range(10):
        for _ in range(20):
            assert bot.get(url).status_code == 200
        clock[0] += 60
    _assert_limited(bot.get(url), 86400)
    clock[0] += 86400
    assert bot.get(url).status_code == 200


def test_calls_are_limited_per_token(scoped, one_window):
    bot, boss = _bearer(scoped, _token(scoped)), _bearer(scoped, _token(scoped, "ci", "admin"))
    codes = [bot.get("/api/me").status_code for _ in range(121)]
    assert codes == [200] * 120 + [429]
    codes = [boss.get("/api/me").status_code for _ in range(601)]
    assert codes == [200] * 600 + [429]


def test_bad_tokens_are_limited_per_ip_and_do_not_lock_out_good_ones(scoped, one_window):
    good = _bearer(scoped, _token(scoped))
    bad = _bearer(scoped, "koyra_wrong")
    assert [bad.get("/api/me").status_code for _ in range(11)] == [401] * 10 + [429]
    assert good.get("/api/me").status_code == 200
    assert _bearer(scoped, "koyra_wrong", ip="192.0.2.2").get("/api/me").status_code == 401


# ----- audit -----------------------------------------------------------------
@pytest.fixture
def lines(caplog):
    audit.log.addHandler(caplog.handler)
    yield lambda: [json.loads(r.getMessage().removeprefix("api-token "))
                   for r in caplog.records if r.name == "koyracloud.audit"]
    audit.log.removeHandler(caplog.handler)


def test_audit_log_shows_info_without_any_logging_setup():
    assert audit.log.handlers and audit.log.isEnabledFor(logging.INFO)
    assert audit.log.propagate is False


def test_every_token_call_writes_one_line_without_the_token(scoped, seeded, lines, caplog):
    token = _token(scoped)
    bot = _bearer(scoped, token)
    bot.get(f"/api/apps/{seeded['app_id']}/status?note=private-query")
    bot.get(f"/api/apps/{seeded['app_id']}/env")
    bot.get("/api/apps/999")
    _bearer(scoped, "koyra_wrong", ip='1 "x": 2').get("/api/me")
    scoped["as_user"]("operator").get("/api/me")     # a person: no line
    got = [{k: v for k, v in x.items() if k != "ms"} for x in lines()]
    base = {"token": "reader", "method": "GET", "ip": "192.0.2.1", "reason": ""}
    assert got == [
        base | {"route": "/api/apps/{app_id}/status", "status": 200,
                "ids": {"app_id": str(seeded["app_id"])}},
        base | {"route": "/api/apps/{app_id}/env", "status": 403, "reason": "not in scope",
                "ids": {"app_id": str(seeded["app_id"])}},
        base | {"route": "/api/apps/{app_id}", "status": 404, "ids": {"app_id": "999"}},
        base | {"token": "?", "route": "/api/me", "status": 401, "ids": {},
                "ip": '1 "x": 2', "reason": "invalid or revoked token"},
    ]
    assert token not in caplog.text and "koyra_wrong" not in caplog.text
    assert "private-query" not in caplog.text.split("api-token", 1)[1].split("\n", 1)[0]


def test_refused_calls_and_writes_are_stored_and_reads_are_not(scoped, seeded):
    bot, boss = _bearer(scoped, _token(scoped)), _bearer(scoped, _token(scoped, "ci", "admin"))
    app = f"/api/apps/{seeded['app_id']}"
    assert bot.get(app).status_code == 200
    assert bot.get(app + "/env").status_code == 403
    assert boss.get(app + "/env").status_code == 200
    assert boss.put(app + "/env", json=[]).status_code == 200
    assert boss.get("/api/tokens").status_code == 403
    assert _bearer(scoped, "koyra_wrong").get("/api/me").status_code == 401
    with scoped["db"].session() as s:
        s.query(ApiToken).filter_by(name="reader").update({"scope": ""})
        s.commit()
    assert bot.get(app).status_code == 401

    out = scoped["as_user"]("operator").get("/api/tokens/events").json()
    assert [(e["token"], e["method"], e["route"], e["status"], e["reason"])
            for e in out["events"]] == [
        ("reader", "GET", "/api/apps/{app_id}", 401, "token has no valid scope"),
        ("ci", "GET", "/api/tokens", 403, "not allowed"),
        ("ci", "PUT", "/api/apps/{app_id}/env", 200, ""),
        ("reader", "GET", "/api/apps/{app_id}/env", 403, "not in scope")]
    assert out["refused"] == 3 and out["last_refused_at"] == out["events"][0]["at"]
    assert out["events"][0]["client_ip"] == "192.0.2.1"
    assert boss.get("/api/tokens/events").status_code == 403


def test_rate_limited_calls_do_not_write_rows(scoped, one_window):
    bot = _bearer(scoped, _token(scoped))
    codes = [bot.post("/api/apps", json={}).status_code for _ in range(130)]
    assert codes == [403] * 120 + [429] * 10
    with scoped["db"].session() as s:
        assert s.query(ApiTokenEvent).count() == 120


def test_old_events_go_per_token(scoped, monkeypatch):
    monkeypatch.setattr(app_mod, "TOKEN_EVENTS_KEPT", 3)
    a, b = _bearer(scoped, _token(scoped)), _bearer(scoped, _token(scoped, "other"))
    b.get("/api/waitlist")
    for _ in range(6):
        a.get("/api/waitlist")
    with scoped["db"].session() as s:
        rows = s.query(ApiTokenEvent).order_by(ApiTokenEvent.id).all()
        assert [(e.id, e.token_name) for e in rows] == [
            (1, "other"), (5, "reader"), (6, "reader"), (7, "reader")]


def test_a_noisy_token_hides_no_write(scoped, seeded, monkeypatch):
    monkeypatch.setattr(app_mod, "TOKEN_EVENTS_KEPT", 3)
    monkeypatch.setattr(app_mod, "TOKEN_EVENTS_SHOWN", 2)
    boss, bot = _bearer(scoped, _token(scoped, "ci", "admin")), _bearer(scoped, _token(scoped))
    assert boss.put(f"/api/apps/{seeded['app_id']}/env", json=[]).status_code == 200
    for _ in range(6):
        boss.get("/api/tokens")
        bot.get("/api/waitlist")
    events = scoped["as_user"]("operator").get("/api/tokens/events").json()["events"]
    assert [(e["token"], e["method"]) for e in events] == [
        ("reader", "GET"), ("ci", "GET"), ("reader", "GET"), ("ci", "GET"), ("ci", "PUT")]


def test_failure_email_and_webhook_hide_known_values(scoped, seeded, monkeypatch):
    from koyracloud import deployer as dep
    log, gone = _leaky_log(scoped["settings"])
    sent = []
    monkeypatch.setattr(dep.httpx, "post", lambda url, json, timeout: sent.append(json))
    d = dep.Deployer(scoped["settings"], scoped["docker"], CryptoBox(scoped["settings"].secret_key))
    with scoped["db"].session() as s:
        s.get(Deploy, seeded["deploy_id"]).log = log
        s.commit()
    hide = d._hide_known(scoped["db"], seeded["app_id"])
    d._post_failure_webhook(scoped["db"], seeded["deploy_id"], "https://hook", "app-a", hide(log))
    assert "listening on 8000" in sent[0]["log_tail"]
    for value in gone:
        assert value not in json.dumps(sent[0]), value
    # If the values cannot be read, the text does not go out at all.
    assert gone[0] not in d._hide_known(scoped["db"], 999_999)(log)


def test_a_failed_event_write_does_not_break_the_call(scoped, monkeypatch):
    bot = _bearer(scoped, _token(scoped))
    ApiTokenEvent.__table__.drop(scoped["db"].engine)
    assert bot.get("/api/waitlist").status_code == 403


# ----- known values in logs --------------------------------------------------
def test_platform_secret_list_is_complete():
    """Every setting read through config._secret must be on the redaction list."""
    from_secret = {f.name for f in dataclasses.fields(Settings)
                   if f.default_factory is not dataclasses.MISSING
                   and "_secret" in f.default_factory.__code__.co_names}
    assert from_secret == set(redact.PLATFORM_SECRETS)


def _leaky_log(settings):
    b64 = base64.b64encode(ENV_VALUE.encode()).decode()
    lines = [ENV_VALUE, json.dumps({"v": ENV_VALUE}), quote(ENV_VALUE, safe=""), b64,
             *(f"12:00:01 {line}" for line in PEM.splitlines()), DB_URL, "password p@ss-w0rd-77",
             f"clone https://user:{REPO_PASSWORD}@host.example/o/r failed",
             f"redis://app-a:{REDIS_PASSWORD}@redis:6379/0", settings.session_secret,
             settings.webhook_secret, settings.secret_key, "listening on 8000"]
    gone = [ENV_VALUE, quote(ENV_VALUE, safe=""), b64.rstrip("="), "MIIlineone1234",
            "MIIlinetwo5678", "w0rd-77", REPO_PASSWORD, REDIS_PASSWORD,
            settings.session_secret, settings.webhook_secret, settings.secret_key]
    return "\n".join(lines) + "\n", gone


def test_known_values_are_hidden_from_everyone(scoped, seeded, monkeypatch):
    log, gone = _leaky_log(scoped["settings"])
    docker = scoped["docker"]
    monkeypatch.setattr(docker, "service_logs", lambda svc, tail=200: log)
    docker.service_statuses["koyra-app-a_app-a"] = {
        "exists": True, "running": 0, "desired": 1, "update_state": "", "errors": [log],
        "tasks": [{"state": "Failed", "desired": "Running", "error": log, "node": "n"}]}
    with scoped["db"].session() as s:
        s.get(Deploy, seeded["deploy_id"]).log = log
        s.get(CronRun, seeded["run_id"]).log = log
        s.get(CronJob, seeded["job_id"]).command = f"run --key '{ENV_VALUE}'"
        s.commit()
    boss, op = _bearer(scoped, _token(scoped, "ci", "admin")), scoped["as_user"]("operator")
    bot = _bearer(scoped, _token(scoped))
    urls = [p.format(**seeded) for p in sorted(auth.LOG_ROUTES)]
    urls.append(f"/api/apps/{seeded['app_id']}/status")
    stream = f"/api/deploys/{seeded['deploy_id']}/logs"
    env_forms = [v for v in gone if v in (ENV_VALUE, quote(ENV_VALUE, safe=""),
                                          base64.b64encode(ENV_VALUE.encode()).decode().rstrip("="))]
    for who, extra in ((op, [stream]), (boss, [stream]),
                       (bot, [f"/api/apps/{seeded['app_id']}/background"])):
        for url in urls + extra:
            r = who.get(url)
            assert r.status_code == 200, url
            # People can read plain env values on the Env tab, so theirs stay.
            # A read token gets no name either: it may not list secrets.
            assert ("[redacted]" if who is bot else "[redacted:") in r.text, url
            assert who is not bot or "[redacted:" not in r.text, url
            for value in gone:
                shown = who is not bot and value in env_forms
                assert (value in r.text) == shown, (url, value)
            if "background" not in url:
                assert "listening on 8000" in r.text, url    # short values stay
    st = op.get(f"/api/apps/{seeded['app_id']}/status").json()
    assert (st["running"], st["desired"], st["tasks"][0]["node"]) == (0, 1, "n")


def test_a_value_on_the_cut_line_is_hidden_whole(scoped, seeded):
    # Cutting first would leave the end of the secret, which no longer matches.
    with scoped["db"].session() as s:
        s.get(Deploy, seeded["deploy_id"]).log = (
            "x" * 5000 + REDIS_PASSWORD + "y" * (12_000 - len(docker_ctl.LOG_CUT_NOTICE) - 6))
        s.commit()
    got = _bearer(scoped, _token(scoped)).get(f"/api/deploys/{seeded['deploy_id']}/log").json()
    assert "8842" not in got["log"] and len(got["log"]) == 12_000


def test_longest_value_wins():
    r = redact.redactor([("SHORT", "abcdefgh"), ("LONG", "abcdefgh-and-more")])
    assert r("x abcdefgh-and-more abcdefgh") == "x [redacted:LONG] [redacted:SHORT]"
    assert redact.redactor([("BLANK", " " * 20), ("E", "")])(" " * 40) == " " * 40


@pytest.mark.parametrize("url,parts", [
    ("https://host/o/r", []), ("git@host:o/r", []),
    ("https://tok3n@host/o/r", ["tok3n", "tok3n"]),
    ("https://user:a@b/c@host/o/r", ["user:a@b/c", "user", "a@b/c"]),
    ("https://host/o/r?access=tok3n%21", ["access=tok3n%21", "tok3n!"]),
])
def test_repo_secrets(url, parts):
    assert redact.repo_secrets(url) == parts


@pytest.mark.parametrize("value,written", [
    ("p@ss!word1", "https://x/?k=p%40ss!word1"),             # encodeURIComponent
    ("p@ss/word=1", "k=p%40ss%2fword%3d1"),                  # lower-case escapes
    ("a&b<c>d-long", r'"a\u0026b\u003cc\u003ed-long"'),      # Go
    ('p\u00e4ss"word', 'p\u00e4ss\\"word'),                    # JSON, not ASCII-only
    ("pass/word-1", r'"pass\/word-1"'),                      # PHP
    ("postgres://svc:pa/ss-w0rd-77@db/x", "password pa/ss-w0rd-77"),
    ("redis://a:first-pw-1@h1,redis://a:second-pw@h2", "first-pw-1"),
])
def test_other_spellings_are_hidden(value, written):
    assert "[redacted]" in redact.redactor([("K", value)], names=False)(written)


def test_failed_clone_keeps_the_repo_login_out_of_every_log(scoped, seeded, capsys):
    from koyracloud import deployer as dep
    events = []

    def cloner(url, *_):
        raise RuntimeError(f"git clone https://user:{REPO_PASSWORD}@host.example/o/r failed "
                           f"near {ENV_VALUE}")
    d = dep.Deployer(scoped["settings"], scoped["docker"],
                     CryptoBox(scoped["settings"].secret_key), cloner=cloner,
                     on_event=lambda *a: events.append(a))
    with scoped["db"].session() as s:
        s.query(Secret).filter_by(key="LOST").delete()   # a deploy stops at it
        row = Deploy(app_id=seeded["app_id"], status="pending")
        s.add(row)
        s.commit()
        new = row.id
    d.run_deploy(scoped["db"], new)
    with scoped["db"].session() as s:
        log = s.get(Deploy, new).log
    err = capsys.readouterr().err
    assert "FAILED: git clone" in log and "RuntimeError" in err and REPO_PASSWORD not in err
    assert ENV_VALUE in log                      # the owner still sees what went wrong
    assert ENV_VALUE not in str(events) and "git clone" in str(events)
    assert REPO_PASSWORD not in log and REPO_PASSWORD not in str(events)
