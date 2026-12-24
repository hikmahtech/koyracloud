"""Read-scope tokens: what they may call, what they may see, and that nothing
else opens up by accident.

The three route sets below are written out by hand on purpose. A new route fails
``test_every_route_is_classified`` until a person decides which set it is in."""
import datetime as dt
import hashlib
import json
import sqlite3

import pytest
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient
from sqlalchemy import event, text

from koyracloud import app as app_mod
from koyracloud import auth
from koyracloud.crypto import CryptoBox
from koyracloud.db import Base
from koyracloud.models import (ApiToken, App, CronJob, CronRun, Deploy, Domain, EnvVar,
                               Secret)
from koyracloud.schemas import strip_url_login

PUBLIC = {
    ("GET", "/api/health"), ("GET", "/metrics"), ("GET", "/api/config"),
    ("GET", "/_k/a.js"), ("POST", "/_k/e"), ("POST", "/api/webhooks/github"),
    ("GET", "/api/auth/login"), ("GET", "/api/auth/callback"), ("POST", "/api/auth/logout"),
    ("POST", "/api/waitlist"), ("GET", "/{full_path:path}"),
}
READ_ALLOWED = {
    ("GET", "/api/me"), ("GET", "/api/apps"), ("GET", "/api/apps/status"),
    ("GET", "/api/apps/{app_id}"), ("GET", "/api/apps/{app_id}/status"),
    ("GET", "/api/apps/{app_id}/uptime"), ("GET", "/api/apps/{app_id}/background"),
    ("GET", "/api/apps/{app_id}/deploys"), ("GET", "/api/apps/{app_id}/runtime-logs"),
    ("GET", "/api/apps/{app_id}/workers/{worker}/logs"),
    ("GET", "/api/apps/{app_id}/cron/{job_id}/runs"),
    ("GET", "/api/apps/{app_id}/cron/{job_id}/runs/{run_id}/log"),
    ("GET", "/api/deploys/{deploy_id}"), ("GET", "/api/deploys/{deploy_id}/log"),
}
READ_DENIED = {
    # Reads: plain env values, people's data, a stream that holds a thread, a GET
    # that writes a row, and things nobody needs yet.
    ("GET", "/api/apps/{app_id}/env"), ("GET", "/api/apps/{app_id}/secrets"),
    ("GET", "/api/apps/{app_id}/members"), ("GET", "/api/apps/{app_id}/notify"),
    ("GET", "/api/apps/{app_id}/analytics"), ("GET", "/api/apps/{app_id}/domains"),
    ("GET", "/api/deploys/{deploy_id}/logs"), ("GET", "/api/allowed-users"),
    ("GET", "/api/waitlist"), ("GET", "/api/tokens"), ("GET", "/api/github/repos"),
    ("GET", "/api/tokens/events"),
    # Writes.
    ("POST", "/api/apps"), ("PATCH", "/api/apps/{app_id}"), ("DELETE", "/api/apps/{app_id}"),
    ("PUT", "/api/apps/{app_id}/env"), ("PUT", "/api/apps/{app_id}/secrets"),
    ("DELETE", "/api/apps/{app_id}/secrets/{key}"), ("POST", "/api/apps/{app_id}/domains"),
    ("DELETE", "/api/apps/{app_id}/domains/{domain_id}"),
    ("POST", "/api/apps/{app_id}/domains/{domain_id}/verify"),
    ("POST", "/api/apps/{app_id}/domains/{domain_id}/primary"),
    ("PUT", "/api/apps/{app_id}/owner"), ("DELETE", "/api/apps/{app_id}/local-data"),
    ("PUT", "/api/apps/{app_id}/members"), ("DELETE", "/api/apps/{app_id}/members/{member}"),
    ("PUT", "/api/apps/{app_id}/notify"), ("PUT", "/api/apps/{app_id}/analytics"),
    ("POST", "/api/apps/{app_id}/cron/{job_id}/run"), ("POST", "/api/apps/{app_id}/deploys"),
    ("POST", "/api/apps/{app_id}/rollback"), ("POST", "/api/test-email"),
    ("POST", "/api/allowed-users"), ("DELETE", "/api/allowed-users/{member}"),
    ("POST", "/api/tokens"), ("DELETE", "/api/tokens/{token_id}"),
    ("PATCH", "/api/tokens/{token_id}"),
}
METHODS = ("GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS")
ENV_MARKER, SECRET_MARKER = "env-marker-31c7f0", "secret-marker-9ad2e4"


@pytest.fixture(autouse=True)
def no_spa(monkeypatch, tmp_path):
    # The SPA answers any GET path when web/dist is built. Without it the results
    # do not depend on a local build.
    monkeypatch.setattr(app_mod, "WEB_DIST", tmp_path / "no-dist")
    # Rate limits have their own tests (test_token_audit.py).
    monkeypatch.setattr(app_mod, "SCOPED_CALLS_PER_MINUTE", 10_000)


def _token(scoped, name="reader", **body):
    body = {"scope": "read", "expires_in_days": 30} | body
    r = scoped["as_user"]("operator").post("/api/tokens", json={"name": name, **body})
    assert r.status_code == 201, r.text
    return r.json()


def _bearer(scoped, token):
    c = TestClient(scoped["app"], follow_redirects=False)
    c.headers["Authorization"] = f"Bearer {token}"
    return c


def _seed(scoped, name):
    """An app with one of everything; returns the ids for the path parameters."""
    crypto = CryptoBox(scoped["settings"].secret_key)
    with scoped["db"].session() as s:
        a = App(name=name, repo_url="https://github.com/example/app", owner_login="operator",
                subdomain_token=name)
        s.add(a)
        s.flush()
        d = Deploy(app_id=a.id, status="live", commit="c" * 40, log="built\n")
        dom = Domain(app_id=a.id, host=f"{name}.example.org", is_primary=True)
        job = CronJob(app_id=a.id, name="nightly", schedule="0 0 * * *", command="true")
        s.add_all([d, dom, job, EnvVar(app_id=a.id, key="PLAIN", value=ENV_MARKER),
                   Secret(app_id=a.id, key="HIDDEN",
                          value_encrypted=crypto.encrypt(SECRET_MARKER))])
        s.flush()
        run = CronRun(cron_job_id=job.id, status="success", exit_code=0, log="ran\n")
        s.add(run)
        s.commit()
        return {"app_id": a.id, "deploy_id": d.id, "domain_id": dom.id, "job_id": job.id,
                "run_id": run.id, "worker": "w", "key": "HIDDEN", "member": "bob",
                "token_id": 1, "full_path": "x"}


def _routes(app):
    return {(m, r.path) for r in app.routes for m in r.methods}


def _dump(db):
    out = {}
    with db.engine.connect() as c:
        for name in Base.metadata.tables:
            if name == "api_token_events":
                continue
            rows = [dict(r._mapping) for r in c.execute(text(f"SELECT * FROM {name}"))]
            for r in rows:
                r.pop("last_used_at", None)
            out[name] = rows
    return out


# ----- 1 + 2: the route lists ------------------------------------------------
def test_every_route_is_classified(client, monkeypatch, tmp_path, env):
    dist = tmp_path / "dist"
    dist.mkdir()
    monkeypatch.setattr(app_mod, "WEB_DIST", dist)   # so the SPA route exists
    app = app_mod.create_app(settings=env["settings"], db=env["db"], docker=env["docker"],
                             deployer=env["deployer"], run_async=False)
    # A mount or a websocket has no methods to classify and skips current_login.
    odd = [r for r in app.routes if type(r) is not APIRoute]
    assert not odd, f"not plain API routes: {odd}"
    assert not PUBLIC & READ_ALLOWED and not PUBLIC & READ_DENIED
    assert not READ_ALLOWED & READ_DENIED
    known, real = PUBLIC | READ_ALLOWED | READ_DENIED, _routes(app)
    assert real - known == set(), "new route: decide whether a read token may call it"
    assert known - real == set(), "these routes no longer exist"


def test_scope_table_matches_this_file():
    assert auth.TOKEN_SCOPES == {"read": READ_ALLOWED}


def test_only_public_routes_skip_the_login_check(scoped):
    """Every other route must refuse a caller with no credentials, or the token
    gate never runs for it."""
    ids = _seed(scoped, "app-a")
    anon = TestClient(scoped["app"], follow_redirects=False)
    for method, path in sorted(READ_ALLOWED | READ_DENIED):
        assert anon.request(method, path.format(**ids)).status_code == 401, (method, path)


# ----- 3 + 4 + 5: refused, nothing written, no value returned ----------------
def test_read_token_reaches_only_its_routes_and_changes_nothing(scoped):
    ids = _seed(scoped, "app-a")
    bot = _bearer(scoped, _token(scoped)["token"])
    docker = scoped["docker"]
    before, calls = _dump(scoped["db"]), repr(vars(docker))
    allowed = 0
    for path in sorted({p for _, p in READ_ALLOWED | READ_DENIED}):
        for method in METHODS:
            if (method, path) in PUBLIC:   # POST /api/waitlist, open to anyone
                continue
            r = bot.request(method, path.format(**ids), json=None if method == "GET" else {})
            where = (method, path, r.status_code)
            if (method, path) in READ_ALLOWED:
                assert r.status_code == 200, where
                allowed += 1
            elif (method, path) in READ_DENIED:
                assert r.status_code == 403, where
            else:   # 403 where another route's template also fits the path
                assert r.status_code in (403, 405), where
            assert ENV_MARKER not in r.text and SECRET_MARKER not in r.text, where
    assert allowed == len(READ_ALLOWED)
    assert _dump(scoped["db"]) == before
    assert repr(vars(docker)) == calls


def test_a_token_changes_nothing_on_public_routes(scoped):
    made = _token(scoped)
    anon = TestClient(scoped["app"], follow_redirects=False)
    bot = _bearer(scoped, made["token"])
    for method, path in sorted(PUBLIC - {("GET", "/{full_path:path}")}):
        assert (bot.request(method, path).status_code
                == anon.request(method, path).status_code), (method, path)
    with scoped["db"].session() as s:   # the header was never even looked up
        assert s.query(ApiToken).one().last_used_at is None


# ----- the layers behind the gate --------------------------------------------
def test_read_token_is_not_an_admin_even_if_the_gate_opens(scoped, monkeypatch):
    ids = _seed(scoped, "app-a")
    bot = _bearer(scoped, _token(scoped)["token"])
    assert bot.get("/api/me").json()["is_admin"] is False
    monkeypatch.setitem(auth.TOKEN_SCOPES, "read",
                        frozenset(PUBLIC | READ_ALLOWED | READ_DENIED))
    for path in ("/api/waitlist", "/api/allowed-users", "/api/tokens"):
        assert bot.get(path).status_code == 403, path
    # No method but GET, whatever the table says.
    assert bot.delete(f"/api/apps/{ids['app_id']}").status_code == 403
    assert bot.put(f"/api/apps/{ids['app_id']}/env", json=[]).status_code == 403


def test_gate_refuses_when_the_route_is_unknown(scoped, monkeypatch):
    bot = _bearer(scoped, _token(scoped)["token"])
    for r in scoped["app"].routes:
        monkeypatch.setattr(r, "path", None)
    assert bot.get("/api/me").status_code == 403


# ----- 6: per-app limit ------------------------------------------------------
def test_token_limited_to_one_app(scoped):
    a, b = _seed(scoped, "app-a"), _seed(scoped, "app-b")
    made = _token(scoped, app_ids=[a["app_id"]])
    assert made["app_ids"] == [a["app_id"]]
    bot = _bearer(scoped, made["token"])
    assert [x["name"] for x in bot.get("/api/apps").json()] == ["app-a"]
    assert list(bot.get("/api/apps/status").json()) == [str(a["app_id"])]
    per_app = [p for _, p in READ_ALLOWED if "{" in p]
    assert len(per_app) == 11
    for path in per_app:
        assert bot.get(path.format(**a)).status_code == 200, path
        assert bot.get(path.format(**b)).status_code == 404, path
    # B's job and run under A's id.
    mixed = b | {"app_id": a["app_id"]}
    assert bot.get("/api/apps/{app_id}/cron/{job_id}/runs".format(**mixed)).status_code == 404


def test_deleting_a_tokens_last_app_does_not_open_the_rest(scoped):
    a, b = _seed(scoped, "app-a"), _seed(scoped, "app-b")
    made = _token(scoped, app_ids=[b["app_id"]])
    bot, op = _bearer(scoped, made["token"]), scoped["as_user"]("operator")
    assert op.delete(f"/api/apps/{b['app_id']}").status_code == 204
    assert bot.get("/api/apps").json() == []
    assert bot.get(f"/api/apps/{a['app_id']}").status_code == 404
    # SQLite hands the highest deleted id to the next app; the token must not follow.
    again = _seed(scoped, "app-c")
    assert again["app_id"] == b["app_id"]
    assert bot.get(f"/api/apps/{again['app_id']}").status_code == 404
    assert op.get("/api/tokens").json()[0]["app_ids"] == []


# ----- creating a token ------------------------------------------------------
@pytest.mark.parametrize("body", [
    {}, {"scope": ""}, {"scope": "root"}, {"scope": None},
    {"scope": "read"}, {"scope": "read", "expires_days": 7},   # "never" must be asked for
    {"scope": "read", "expires_in_days": 3651}, {"scope": "read", "expires_in_days": 0},
    {"scope": "read", "expires_in_days": 30, "app_ids": []},   # none, or all?
    {"scope": "admin", "app_ids": [1]},                    # would not be enforced
])
def test_create_refuses_unclear_or_unlimited_tokens(scoped, body):
    _seed(scoped, "app-a")
    r = scoped["as_user"]("operator").post("/api/tokens", json={"name": "x"} | body)
    assert r.status_code == 422, r.text


def test_create_refuses_an_app_that_does_not_exist_yet(scoped):
    r = scoped["as_user"]("operator").post("/api/tokens", json={
        "name": "x", "scope": "read", "expires_in_days": 1, "app_ids": [7]})
    assert r.status_code == 400


# ----- 7: lifecycle ----------------------------------------------------------
def test_me_reports_scope_and_expiry(scoped):
    made = _token(scoped, expires_in_days=90)
    me = _bearer(scoped, made["token"]).get("/api/me").json()
    assert me == {"login": "token:reader", "is_admin": False, "scope": "read",
                  "expires_at": made["expires_at"]}
    left = dt.datetime.fromisoformat(me["expires_at"]) - dt.datetime.now(dt.timezone.utc)
    assert dt.timedelta(days=89) < left <= dt.timedelta(days=90)
    assert scoped["as_user"]("operator").get("/api/me").json() == {
        "login": "operator", "is_admin": True}


@pytest.mark.parametrize("change,status", [
    ({"expires_at": dt.datetime(2020, 1, 1)}, 401),
    ({"revoked_at": dt.datetime(2020, 1, 1)}, 401),
    ({"scope": ""}, 401), ({"scope": "deploy"}, 401),
    ({"scope": "admin"}, 401),              # a changed column must not promote it
    ({"created_by": "former-admin"}, 403), ({"created_by": ""}, 403),
])
def test_token_that_is_no_longer_good_is_refused(scoped, change, status):
    bot = _bearer(scoped, _token(scoped)["token"])
    assert bot.get("/api/apps").status_code == 200
    with scoped["db"].session() as s:
        s.query(ApiToken).update(change)
        s.commit()
    assert bot.get("/api/apps").status_code == status
    assert bot.get("/api/allowed-users").status_code == status


def test_admin_token_may_have_an_expiry(scoped):
    made = _token(scoped, name="ci", scope="admin", expires_in_days=7)
    bot = _bearer(scoped, made["token"])
    assert bot.get("/api/allowed-users").status_code == 200
    with scoped["db"].session() as s:
        s.query(ApiToken).update({"expires_at": dt.datetime(2020, 1, 1)})
        s.commit()
    assert bot.get("/api/allowed-users").status_code == 401


def test_expiry_is_optional_and_can_be_changed(scoped):
    op = scoped["as_user"]("operator")
    made = _token(scoped, expires_in_days=None)
    bot = _bearer(scoped, made["token"])
    url = f"/api/tokens/{made['id']}"
    assert made["expires_at"] is None and bot.get("/api/apps").status_code == 200

    out = op.patch(url, json={"expires_in_days": 7}).json()
    left = dt.datetime.fromisoformat(out["expires_at"]) - dt.datetime.now(dt.timezone.utc)
    assert dt.timedelta(days=6) < left <= dt.timedelta(days=7) and "token" not in out
    with scoped["db"].session() as s:
        s.query(ApiToken).update({"expires_at": dt.datetime(2020, 1, 1)})
        s.commit()
    assert bot.get("/api/apps").status_code == 401
    assert op.patch(url, json={"expires_in_days": None}).json()["expires_at"] is None
    assert bot.get("/api/apps").status_code == 200

    for bad in ({}, {"expires_in_days": 0}, {"expires_in_days": 3651}):   # {} is not "never"
        assert op.patch(url, json=bad).status_code == 422
    admin_bot = _bearer(scoped, _token(scoped, name="ci", scope="admin")["token"])
    assert admin_bot.patch(url, json={"expires_in_days": 7}).status_code == 403   # people only
    assert op.patch("/api/tokens/999", json={"expires_in_days": 7}).status_code == 404
    assert op.delete(url).status_code == 204
    assert op.patch(url, json={"expires_in_days": None}).status_code == 409
    assert bot.get("/api/apps").status_code == 401


def test_a_release_from_before_scopes_does_not_know_a_read_token(scoped):
    """It would look the token up by its plain sha256 and make it an admin."""
    made = _token(scoped)
    with scoped["db"].session() as s:
        assert s.query(ApiToken).one().token_sha256 != auth.hash_api_token(made["token"])


# ----- migration -------------------------------------------------------------
OLD_API_TOKENS = """
CREATE TABLE api_tokens (
    id INTEGER NOT NULL, name VARCHAR(64) NOT NULL, token_sha256 VARCHAR(64) NOT NULL,
    created_by VARCHAR(128) NOT NULL, created_at DATETIME NOT NULL,
    last_used_at DATETIME, revoked_at DATETIME, PRIMARY KEY (id))"""


def _make_old(db, tokens):
    """Put api_tokens back to its shape before scopes, holding these tokens."""
    raw = sqlite3.connect(db.engine.url.database)
    raw.execute("DROP TABLE api_tokens")
    raw.execute(OLD_API_TOKENS)
    for name, token, revoked in tokens:
        raw.execute("INSERT INTO api_tokens (name, token_sha256, created_by, created_at, "
                    "revoked_at) VALUES (?, ?, 'operator', '2026-01-01 00:00:00', ?)",
                    (name, auth.hash_api_token(token), revoked))
    raw.commit()
    raw.close()


def test_tokens_from_before_scopes_stay_admins(scoped):
    db = scoped["db"]
    _make_old(db, [("old", "koyra_old", None), ("gone", "koyra_gone", "2026-02-01 00:00:00")])
    db.create_all()

    ids = _seed(scoped, "app-a")
    bot = _bearer(scoped, "koyra_old")
    assert bot.get("/api/me").json() == {"login": "token:old", "is_admin": True,
                                         "scope": "admin", "expires_at": None}
    assert bot.get(f"/api/apps/{ids['app_id']}/env").json() == [
        {"key": "PLAIN", "value": ENV_MARKER}]
    assert bot.get("/api/waitlist").status_code == 200
    r = bot.post("/api/apps", json={"name": "made-by-old",
                                    "repo_url": "https://github.com/example/app"})
    assert r.status_code == 201 and r.json()["owner_login"] == "token:old"
    assert bot.delete(f"/api/apps/{r.json()['id']}").status_code == 204
    assert bot.get("/api/tokens").status_code == 403
    assert _bearer(scoped, "koyra_gone").get("/api/me").status_code == 401

    # A row written later with no scope is refused, also after the next restart.
    with db.engine.begin() as c:
        c.execute(text("INSERT INTO api_tokens (name, token_sha256, created_by, created_at) "
                       "VALUES ('bare', :h, 'operator', '2026-01-01 00:00:00')"),
                  {"h": auth.hash_api_token("koyra_bare")})
    db.create_all()
    assert _bearer(scoped, "koyra_bare").get("/api/me").status_code == 401
    assert bot.get("/api/me").status_code == 200


def test_migration_cut_short_runs_again(scoped):
    """A crash after the ALTER must not leave old tokens without a scope."""
    db = scoped["db"]
    _make_old(db, [("old", "koyra_old", None)])

    def crash(conn, cursor, statement, *_):
        if statement.startswith("UPDATE api_tokens"):
            raise RuntimeError("killed")
    event.listen(db.engine, "before_cursor_execute", crash)
    with pytest.raises(RuntimeError):
        db.create_all()
    event.remove(db.engine, "before_cursor_execute", crash)
    db.create_all()
    assert _bearer(scoped, "koyra_old").get("/api/me").json()["is_admin"] is True


# ----- repo URL logins -------------------------------------------------------
@pytest.mark.parametrize("url,shown", [
    ("https://github.com/o/r", "https://github.com/o/r"),
    ("https://github.com/o/r.git", "https://github.com/o/r.git"),
    ("https://user:tok3n@host.example/o/r", "https://host.example/o/r"),
    ("https://tok3n@host.example:8443/o/r", "https://host.example:8443/o/r"),
    ("https://user:a@tok3n@host.example/o/r", "https://host.example/o/r"),
    ("https://host.example/o/r?access=tok3n", "https://host.example/o/r"),
    ("https://user:a/tok3n@host.example/o/r", "(hidden)"),
    ("https://user:a?tok3n@host.example/o/r", "(hidden)"),
    ("https://user:a#tok3n@host.example/o/r", "(hidden)"),
    ("git@github.com:o/r.git", "git@github.com:o/r.git"),
    ("git@tok3n@host:o/r", "(hidden)"),
])
def test_strip_url_login(url, shown):
    assert strip_url_login(url) == shown


def test_repo_login_is_hidden_from_a_read_token_and_kept_on_save(scoped):
    url = "https://user:tok3n@host.example/o/r"
    ids = _seed(scoped, "app-a")
    path = f"/api/apps/{ids['app_id']}"
    failed_clone = f"git clone -- {url} . failed: unable to access '{url}'\n"
    with scoped["db"].session() as s:
        s.get(App, ids["app_id"]).repo_url = url
        s.get(Deploy, ids["deploy_id"]).log = failed_clone
        s.commit()
    bot, op = _bearer(scoped, _token(scoped)["token"]), scoped["as_user"]("operator")
    for where in ("/api/apps", path, f"/api/deploys/{ids['deploy_id']}/log"):
        body = bot.get(where).text
        assert "tok3n" not in body and "https://host.example/o/r" in body, where
    # The Settings form reads the URL and sends it back with every save.
    form = op.get(path).json()
    assert op.patch(path, json={"repo_url": form["repo_url"], "branch": "dev"}).status_code == 200
    with scoped["db"].session() as s:
        obj = s.get(App, ids["app_id"])
        assert (obj.repo_url, obj.branch) == (url, "dev")


# ----- the size of a log response --------------------------------------------
@pytest.mark.parametrize("log", [
    "".join(f"line {i}\n" for i in range(5000)),
    "x" * 50_000 + "END",
    "\n".join("y" * 300 for _ in range(150)) + "\nEND",
    "\u2028".join(["z"] * 900 + ["END"]),
], ids=["many-lines", "one-long-line", "long-lines", "odd-newlines"])
def test_logs_for_a_read_token_are_capped(scoped, monkeypatch, log):
    ids = _seed(scoped, "app-a")
    with scoped["db"].session() as s:
        s.get(Deploy, ids["deploy_id"]).log = log
        s.get(CronRun, ids["run_id"]).log = log
        s.commit()
    monkeypatch.setattr(scoped["docker"], "service_logs", lambda svc, tail=200: log)
    bot, op = _bearer(scoped, _token(scoped)["token"]), scoped["as_user"]("operator")
    paths = [p for _, p in READ_ALLOWED if p.endswith(("/log", "logs"))]
    assert len(paths) == 4
    for path in paths:
        url = path.format(**ids)
        full = op.get(url, params={"tail": 1000}).json()
        key = "log" if "log" in full else "logs"
        assert full[key] == log          # the dashboard still gets all of it
        got = bot.get(url, params={"tail": 1000}).json()[key]
        assert len(got) <= 12_000 and len(got.splitlines()) <= 200, path
        assert got.startswith("[koyra] log cut")
        assert got.rstrip().endswith(log.rstrip()[-3:])


def test_short_log_is_not_touched():
    log = "a\n" * 200
    assert app_mod.cut_log(log) == log
    assert json.dumps(app_mod.cut_log("")) == '""'


@pytest.mark.parametrize("prefix", ["", "read:", "admin:"])
def test_no_form_of_a_read_token_has_an_admin_hash(scoped, prefix):
    """Neither after a rollback (the old release looks up a plain sha256) nor
    after someone changes the scope column."""
    token = _token(scoped)["token"]
    with scoped["db"].session() as s:
        row = s.query(ApiToken).one()
        assert row.token_sha256 != hashlib.sha256((prefix + token).encode()).hexdigest()
        row.scope = "admin"
        s.commit()
    assert _bearer(scoped, prefix + token).get("/api/me").status_code == 401


def test_a_plain_string_that_looks_like_a_token_has_no_rights():
    login = auth.TokenLogin("ci", "admin", None, None)
    assert login == "token:ci" and not isinstance(str(login) + "", auth.TokenLogin)


def test_token_calls_do_not_hold_two_connections(scoped):
    """A second connection taken while a route holds its first can use up the pool."""
    app_id = _seed(scoped, "one")["app_id"]
    bot = _bearer(scoped, _token(scoped)["token"])
    engine, held, worst = scoped["db"].engine, [0], [0]

    def out(*_):
        held[0] += 1
        worst[0] = max(worst[0], held[0])

    def back(*_):
        held[0] -= 1
    event.listen(engine, "checkout", out)
    event.listen(engine, "checkin", back)
    for url in ("/api/apps", f"/api/apps/{app_id}", f"/api/apps/{app_id}/background",
                f"/api/apps/{app_id}/runtime-logs"):
        assert bot.get(url).status_code == 200
    assert worst[0] == 1


def test_url_logins_in_cron_commands_and_task_errors_are_hidden(scoped):
    ids = _seed(scoped, "one")
    leak = "curl https://svc:s3cretpass@api.example.com/run"
    scoped["docker"].service_statuses["koyra-one_one"] = {
        "exists": True, "running": 0, "desired": 1, "errors": [leak],
        "tasks": [{"state": "Failed", "error": leak}]}
    with scoped["db"].session() as s:
        s.get(CronJob, ids["job_id"]).command = leak
        s.commit()
    bot = _bearer(scoped, _token(scoped)["token"])
    for page in ("background", "status"):
        text_ = bot.get(f"/api/apps/{ids['app_id']}/{page}").text
        assert "s3cretpass" not in text_ and "https://api.example.com/run" in text_


def test_repo_change_logs_no_login(scoped, caplog):
    op = scoped["as_user"]("operator")
    a = op.post("/api/apps", json={"name": "z", "repo_url": "https://u:tok-old1@github.com/o/r"}).json()
    assert op.patch(f"/api/apps/{a['id']}",
                    json={"repo_url": "https://u:tok-new2@github.com/o/r2"}).status_code == 200
    assert "https://github.com/o/r2" in caplog.text
    assert "tok-old1" not in caplog.text and "tok-new2" not in caplog.text


def test_new_date_column_uses_a_type_postgres_has():
    from sqlalchemy.dialects import postgresql, sqlite
    col = ApiToken.__table__.c.expires_at.type
    assert col.compile(postgresql.dialect()) == "TIMESTAMP WITH TIME ZONE"
    assert col.compile(sqlite.dialect()) == "DATETIME"
