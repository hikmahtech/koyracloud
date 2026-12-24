"""Unit tests for the pure modules: manifest, crypto, auth, stack_render."""
import json
import os
import sqlite3
import time
import types
from pathlib import Path

import pytest

from koyracloud import auth, backup
from koyracloud.config import Settings, _secret
from koyracloud.crypto import CryptoBox, generate_key
from koyracloud.docker_ctl import CLIDockerControl
from koyracloud.manifest import parse_manifest
from koyracloud.stack_render import app_host, auto_subdomain, render_stack

VALID = """
name: demo
runtime: python+node
port: 8000
start: uvicorn app:app
healthcheck: /health
subdomain: demo.apps.example.com
env: {A: "1"}
secrets: [SECRET_KEY]
"""


# --- manifest ---------------------------------------------------------------
def test_parse_manifest_ok():
    m = parse_manifest(VALID)
    assert m.name == "demo"
    assert m.port == 8000
    assert m.secrets == ["SECRET_KEY"]


def test_parse_manifest_static_ok():
    m = parse_manifest("name: site\nruntime: static\n")  # no start needed
    assert m.runtime == "static"
    assert m.healthcheck == "/"   # defaulted


def test_parse_manifest_bad_runtime():
    with pytest.raises(Exception):
        parse_manifest("name: x\nstart: y\nruntime: ruby\n")


def test_parse_manifest_missing_start():
    with pytest.raises(Exception):
        parse_manifest("name: x\n")


def test_parse_manifest_not_mapping():
    with pytest.raises(ValueError):
        parse_manifest("- a\n- b\n")


def test_parse_manifest_static_spa_headers_default():
    m = parse_manifest("name: site\nruntime: static\n")
    assert m.spa is None and m.headers == {}


def test_parse_manifest_static_spa_and_headers():
    m = parse_manifest(
        "name: site\nruntime: static\nspa: true\n"
        "headers:\n  X-Frame-Options: DENY\n  Cache-Control: no-cache\n")
    assert m.spa is True
    assert m.headers == {"X-Frame-Options": "DENY", "Cache-Control": "no-cache"}


# --- crypto -----------------------------------------------------------------
def test_crypto_roundtrip():
    box = CryptoBox(generate_key())
    assert box.decrypt(box.encrypt("s3cr3t")) == "s3cr3t"


def test_crypto_ciphertext_differs_from_plaintext():
    box = CryptoBox(generate_key())
    assert box.encrypt("hello") != "hello"


def test_crypto_ephemeral_flag():
    assert CryptoBox("").ephemeral is True
    assert CryptoBox(generate_key()).ephemeral is False


# --- config secret resolution ----------------------------------------------
def test_secret_prefers_file(tmp_path, monkeypatch):
    f = tmp_path / "sk"
    f.write_text("from-file\n")
    monkeypatch.setenv("KOYRA_SECRET_KEY_FILE", str(f))
    monkeypatch.setenv("KOYRA_SECRET_KEY", "from-env")
    assert _secret("KOYRA_SECRET_KEY") == "from-file"  # file wins, stripped


def test_secret_falls_back_to_env(tmp_path, monkeypatch):
    monkeypatch.delenv("KOYRA_SECRET_KEY_FILE", raising=False)
    monkeypatch.setenv("KOYRA_SECRET_KEY", "from-env")
    assert _secret("KOYRA_SECRET_KEY") == "from-env"


# --- auth -------------------------------------------------------------------
def test_is_allowed():
    assert auth.is_allowed("Arshad", ["arshad", "bob"]) is True
    assert auth.is_allowed("eve", ["arshad"]) is False
    assert auth.is_allowed("anyone", []) is False  # fail-closed


def test_session_roundtrip():
    tok = auth.make_session("arshad", "secret")
    assert auth.read_session(tok, "secret") == "arshad"


def test_session_wrong_secret():
    tok = auth.make_session("arshad", "secret")
    assert auth.read_session(tok, "other") is None


def test_session_expired():
    tok = auth.make_session("arshad", "secret")
    assert auth.read_session(tok, "secret", max_age=-1) is None


def test_authorize_url():
    url = auth.authorize_url("cid", "https://x/cb", "st")
    assert url.startswith("https://github.com/login/oauth/authorize?")
    assert "client_id=cid" in url and "state=st" in url


# --- webhooks ---------------------------------------------------------------
def test_webhook_signature_roundtrip():
    import hashlib
    import hmac

    from koyracloud import webhooks
    body = b'{"ref":"refs/heads/main"}'
    sig = "sha256=" + hmac.new(b"shh", body, hashlib.sha256).hexdigest()
    assert webhooks.verify_signature("shh", body, sig) is True
    assert webhooks.verify_signature("shh", body, "sha256=deadbeef") is False
    assert webhooks.verify_signature("", body, sig) is False
    assert webhooks.verify_signature("shh", body, None) is False


def test_webhook_repo_slug():
    from koyracloud import webhooks
    for url in ["https://github.com/Owner/Repo", "https://github.com/Owner/Repo.git",
                "git@github.com:Owner/Repo.git", "https://github.com/Owner/Repo/"]:
        assert webhooks.repo_slug(url) == "owner/repo"


def test_webhook_branch_from_ref():
    from koyracloud import webhooks
    assert webhooks.branch_from_ref("refs/heads/main") == "main"
    assert webhooks.branch_from_ref("refs/tags/v1") is None


# --- static heuristic -------------------------------------------------------
def test_resolve_manifest_synthesizes_static(tmp_path):
    from koyracloud.deployer import resolve_manifest
    (tmp_path / "index.html").write_text("<html></html>")   # static, no manifest
    m, synthesized = resolve_manifest(tmp_path, "mysite")
    assert synthesized is True and m.runtime == "static" and m.name == "mysite"
    assert (tmp_path / ".paas" / "app.yaml").is_file()      # written to the volume


def test_resolve_manifest_prefers_real(tmp_path):
    from koyracloud.deployer import resolve_manifest
    (tmp_path / ".paas").mkdir()
    (tmp_path / ".paas" / "app.yaml").write_text("name: a\nruntime: python\nstart: x\n")
    m, synthesized = resolve_manifest(tmp_path, "a")
    assert synthesized is False and m.runtime == "python"


def test_resolve_manifest_errors_when_not_static(tmp_path):
    import pytest as _pytest
    from koyracloud.deployer import resolve_manifest
    (tmp_path / "server.py").write_text("print('hi')")       # no manifest, not static
    with _pytest.raises(FileNotFoundError):
        resolve_manifest(tmp_path, "a")


def test_resolve_manifest_reads_chosen_path(tmp_path):
    from koyracloud.deployer import resolve_manifest
    (tmp_path / ".paas").mkdir()
    (tmp_path / ".paas" / "app.yaml").write_text("name: a\nruntime: python\nstart: x\npersist: [media]\n")
    (tmp_path / ".paas" / "tenant.yaml").write_text("name: a\nruntime: python\nstart: x\n")
    m, synthesized = resolve_manifest(tmp_path, "a", ".paas/tenant.yaml")
    assert synthesized is False and m.persist == []


def test_resolve_manifest_chosen_path_must_exist(tmp_path):
    """No fallback to .paas/app.yaml: that would deploy what the app opted out of."""
    import pytest as _pytest
    from koyracloud.deployer import resolve_manifest
    (tmp_path / ".paas").mkdir()
    (tmp_path / ".paas" / "app.yaml").write_text("name: a\nruntime: python\nstart: x\n")
    with _pytest.raises(FileNotFoundError, match="tenant.yaml"):
        resolve_manifest(tmp_path, "a", ".paas/tenant.yaml")


def test_resolve_manifest_chosen_path_stays_in_repo(tmp_path):
    import pytest as _pytest
    from koyracloud.deployer import resolve_manifest
    repo = tmp_path / "repo"
    repo.mkdir()
    (tmp_path / "outside.yaml").write_text("name: a\nruntime: python\nstart: x\n")
    (repo / "link.yaml").symlink_to(tmp_path / "outside.yaml")
    for bad in ("../outside.yaml", str(tmp_path / "outside.yaml"), "link.yaml"):
        with _pytest.raises(ValueError, match="inside the repo"):
            resolve_manifest(repo, "a", bad)


def _manifest_cloner(dest: Path) -> str:
    (dest / ".paas").mkdir(parents=True, exist_ok=True)
    (dest / ".paas" / "app.yaml").write_text(
        "name: lens-inventory\nruntime: python\nstart: x\npersist: [media]\n"
        "cron:\n  - name: reset\n    schedule: '0 0 * * *'\n    command: y\n")
    (dest / ".paas" / "tenant.yaml").write_text(
        "name: lens-inventory\nruntime: python\nstart: x\n"
        "cron:\n  - name: nightly\n    schedule: '0 1 * * *'\n    command: z\n")
    return "deadbeefcafef00dba5eba11c0ffee0011223344"


def _deploy_with(env, env_vars=(), secrets=()):
    from koyracloud.models import Deploy, EnvVar, Secret
    env["deployer"].cloner = lambda repo_url, ref, token, dest: _manifest_cloner(dest)
    app_id, deploy_id = _make_deploy(env)
    with env["db"].session() as s:
        for k, v in env_vars:
            s.add(EnvVar(app_id=app_id, key=k, value=v))
        for k, v in secrets:
            s.add(Secret(app_id=app_id, key=k, value_encrypted=env["crypto"].encrypt(v)))
        s.commit()
    env["deployer"].run_deploy(env["db"], deploy_id)
    with env["db"].session() as s:
        return app_id, s.get(Deploy, deploy_id)


def test_deploy_uses_koyra_manifest_and_hides_it(env):
    """KOYRA_MANIFEST picks the manifest (no persist, only its own cron) and,
    like KOYRA_GIT_TOKEN, reaches neither the build, the container nor a cron job."""
    from koyracloud import scheduler
    from koyracloud.models import CronJob
    app_id, d = _deploy_with(env, env_vars=[("KOYRA_MANIFEST", ".paas/tenant.yaml")],
                             secrets=[("KOYRA_GIT_TOKEN", "t")])
    assert d.status == "live", d.log
    assert "from .paas/tenant.yaml" in d.log
    with env["db"].session() as s:
        jobs = s.query(CronJob).filter_by(app_id=app_id).all()
        assert [j.name for j in jobs] == ["nightly"]
        jid = jobs[0].id
    _, stack = env["docker"].deployed[-1]
    assert "volumes" not in stack or not stack["volumes"]
    assert "KOYRA_MANIFEST" not in json.dumps(stack) and "KOYRA_GIT_TOKEN" not in json.dumps(stack)
    assert all("KOYRA_MANIFEST" not in args for _, _, args, _ in env["docker"].builds)
    scheduler.launch(env["db"], env["docker"], env["settings"], env["crypto"], jid)
    job_env = env["docker"].jobs[-1]["env"]
    assert "KOYRA_MANIFEST" not in job_env and "KOYRA_GIT_TOKEN" not in job_env


def test_deploy_refuses_blank_koyra_manifest(env):
    _, d = _deploy_with(env, env_vars=[("KOYRA_MANIFEST", "  ")])
    assert d.status == "failed" and "KOYRA_MANIFEST is blank" in d.log
    assert not env["docker"].deployed


def test_deploy_refuses_koyra_manifest_as_secret(env):
    _, d = _deploy_with(env, secrets=[("KOYRA_MANIFEST", ".paas/tenant.yaml")])
    assert d.status == "failed" and "set as a secret" in d.log
    assert not env["docker"].deployed


# --- notifier ---------------------------------------------------------------
def test_render_event():
    from koyracloud import notifier
    subj, html = notifier.render_event("deploy_failed", "myapp", "boom", "myapp.example.com")
    assert "myapp" in subj and "failed" in subj.lower()
    assert "boom" in html
    subj2, _ = notifier.render_event("down", "myapp", host="myapp.example.com")
    assert "down" in subj2.lower()


def test_render_event_escapes_html():
    from koyracloud import notifier
    _, body = notifier.render_event("deploy_failed", "app",
                                    detail="<script>alert(1)</script>", host="")
    assert "<script>alert(1)</script>" not in body
    assert "&lt;script&gt;" in body


def test_send_email_inert_without_key():
    from koyracloud import notifier
    s = Settings(resend_api_key="")
    assert notifier.send_email(s, "to@x.com", "s", "<b>") is False


def test_send_email_posts_with_key():
    from koyracloud import notifier

    class FakeResp:
        status_code = 200

    class FakeClient:
        def __init__(self):
            self.calls = []

        def post(self, url, headers=None, json=None):
            self.calls.append((url, headers, json))
            return FakeResp()

        def close(self):
            pass

    fc = FakeClient()
    s = Settings(resend_api_key="re_test", email_from="koyracloud <d@k.com>")
    assert notifier.send_email(s, "to@x.com", "subj", "<b>hi</b>", client=fc) is True
    url, headers, payload = fc.calls[0]
    assert url.endswith("/emails")
    assert headers["Authorization"] == "Bearer re_test"
    assert payload["to"] == ["to@x.com"] and payload["from"] == "koyracloud <d@k.com>"


# --- analytics --------------------------------------------------------------
def test_visitor_hash_stable_and_daily_rotation():
    from koyracloud import analytics
    a = analytics.visitor_hash("sec", "site", "1.2.3.4", "ua", day="2026-06-11")
    b = analytics.visitor_hash("sec", "site", "1.2.3.4", "ua", day="2026-06-11")
    c = analytics.visitor_hash("sec", "site", "1.2.3.4", "ua", day="2026-06-12")
    assert a == b and a != c and len(a) == 16


def test_visitor_hash_differs_by_visitor():
    from koyracloud import analytics
    a = analytics.visitor_hash("sec", "site", "1.2.3.4", "ua", day="d")
    b = analytics.visitor_hash("sec", "site", "9.9.9.9", "ua", day="d")
    assert a != b


def test_analytics_render_injects_env():
    m = parse_manifest("name: site\nruntime: static\n")
    stack = render_stack(m, app_name="site", image="img", env_overrides={}, secret_values={},
                         settings=_settings(), analytics_site="tok123")
    env = stack["services"]["site"]["environment"]
    assert env["KOYRA_ANALYTICS_SITE"] == "tok123" and "KOYRA_ANALYTICS_URL" in env


def test_static_spa_headers_render_injects_env():
    m = parse_manifest(
        "name: site\nruntime: static\nspa: false\n"
        "headers:\n  Content-Security-Policy: \"default-src 'self'\"\n")
    stack = render_stack(m, app_name="site", image="img", env_overrides={},
                         secret_values={}, settings=_settings())
    env = stack["services"]["site"]["environment"]
    assert env["KOYRA_SPA"] == "0"
    assert json.loads(env["KOYRA_HEADERS"]) == {"Content-Security-Policy": "default-src 'self'"}


def test_static_no_spa_headers_env_by_default():
    m = parse_manifest("name: site\nruntime: static\n")
    stack = render_stack(m, app_name="site", image="img", env_overrides={},
                         secret_values={}, settings=_settings())
    env = stack["services"]["site"]["environment"]
    assert "KOYRA_SPA" not in env and "KOYRA_HEADERS" not in env


# --- stack_render -----------------------------------------------------------
def _settings():
    return Settings(apps_domain="apps.example.com", nfs_base="/nfs/koyracloud",
                    nfs_server="10.0.0.9",
                    runtime_image="img:latest", traefik_network="traefik_public",
                    cert_resolver="letsencrypt", https_entrypoint="websecure")


def test_app_host_uses_manifest_subdomain():
    m = parse_manifest(VALID)
    assert app_host(m, "demo", _settings()) == "demo.apps.example.com"


def test_app_host_derives_when_blank():
    m = parse_manifest("name: x\nstart: y\nport: 8000\n")
    assert app_host(m, "x", _settings()) == "x.apps.example.com"


def test_auto_subdomain_appends_token():
    assert auto_subdomain("demo", "ab12cd", _settings()) == "demo-ab12cd.apps.example.com"
    # no token (pre-token apps) → bare name
    assert auto_subdomain("demo", "", _settings()) == "demo.apps.example.com"


def test_app_host_derives_with_token():
    m = parse_manifest("name: x\nstart: y\nport: 8000\n")
    assert app_host(m, "x", _settings(), token="ab12cd") == "x-ab12cd.apps.example.com"


def test_render_stack_traefik_and_image():
    m = parse_manifest(VALID)
    stack = render_stack(m, app_name="demo", image="reg/koyra-app-demo:abc",
                         env_overrides={"B": "2"},
                         secret_values={"SECRET_KEY": "v"}, settings=_settings())
    svc = stack["services"]["demo"]
    labels = svc["deploy"]["labels"]
    assert "traefik.enable=true" in labels
    assert any("Host(`demo.apps.example.com`)" in lbl for lbl in labels)
    assert any("loadbalancer.server.port=8000" in lbl for lbl in labels)
    assert svc["image"] == "reg/koyra-app-demo:abc"   # runs the prebuilt image
    assert "volumes" not in svc                         # no persist dirs → no NFS mount
    assert svc["deploy"]["update_config"]["order"] == "start-first"
    assert stack["networks"]["traefik_public"]["external"] is True


def test_render_stack_persist_nfs_volumes_no_pinning():
    # With an NFS server configured, persist dirs are NFS-driver volumes (Docker
    # mounts the NFS on whichever node runs the app), and the app is NOT pinned.
    m = parse_manifest("name: x\nstart: y\nport: 8000\npersist: [data, uploads]\n")
    stack = render_stack(m, app_name="x", image="img", env_overrides={},
                         secret_values={}, settings=_settings())
    svc = stack["services"]["x"]
    assert svc["volumes"] == ["koyra-x-data:/app/data", "koyra-x-uploads:/app/uploads"]
    assert "placement" not in svc["deploy"]      # no node pin
    vol = stack["volumes"]["koyra-x-data"]
    assert vol["driver"] == "local"
    assert vol["driver_opts"]["type"] == "nfs"
    assert vol["driver_opts"]["o"] == "addr=10.0.0.9,rw,nfsvers=4"
    assert vol["driver_opts"]["device"] == ":/nfs/koyracloud/x/data"


def test_render_stack_persist_bind_fallback_without_nfs_server():
    from dataclasses import replace
    s = replace(_settings(), nfs_server="")
    m = parse_manifest("name: x\nstart: y\nport: 8000\npersist: [data]\n")
    stack = render_stack(m, app_name="x", image="img", env_overrides={},
                         secret_values={}, settings=s)
    assert stack["services"]["x"]["volumes"] == ["/nfs/koyracloud/x/data:/app/data"]
    assert "volumes" not in stack                # no named NFS volumes


def test_render_stack_env_precedence_no_koyra_runtime_vars():
    m = parse_manifest(VALID)  # manifest env A=1
    stack = render_stack(m, app_name="demo", image="img",
                         env_overrides={"A": "override"},
                         secret_values={"SECRET_KEY": "v"}, settings=_settings())
    env = stack["services"]["demo"]["environment"]
    assert env["A"] == "override"            # control-plane env overrides manifest
    assert env["SECRET_KEY"] == "v"          # secret injected
    # runtime no longer clones — no KOYRA_REPO_URL/REF/GIT_TOKEN/WORKSPACE leak
    assert not any(k.startswith("KOYRA_REPO") or k.startswith("KOYRA_REF")
                   or k.startswith("KOYRA_GIT") or k.startswith("KOYRA_WORK") for k in env)


def test_render_stack_no_constraint_by_default():
    m = parse_manifest(VALID)
    stack = render_stack(m, app_name="demo", image="img", env_overrides={},
                         secret_values={}, settings=_settings())
    assert "placement" not in stack["services"]["demo"]["deploy"]


def test_render_stack_pins_to_app_node():
    from dataclasses import replace
    s = replace(_settings(), app_node="node1")
    m = parse_manifest(VALID)
    stack = render_stack(m, app_name="demo", image="img", env_overrides={},
                         secret_values={}, settings=s)
    assert stack["services"]["demo"]["deploy"]["placement"]["constraints"] == \
        ["node.hostname == node1"]


def test_render_stack_pins_to_per_app_node():
    m = parse_manifest(VALID)
    stack = render_stack(m, app_name="demo", image="img", env_overrides={},
                         secret_values={}, settings=_settings(), pin_node="lam")
    assert stack["services"]["demo"]["deploy"]["placement"]["constraints"] == \
        ["node.hostname == lam"]


def test_render_stack_per_app_pin_overrides_app_node():
    from dataclasses import replace
    s = replace(_settings(), app_node="node1")
    m = parse_manifest(VALID)
    stack = render_stack(m, app_name="demo", image="img", env_overrides={},
                         secret_values={}, settings=s, pin_node="lam")
    assert stack["services"]["demo"]["deploy"]["placement"]["constraints"] == \
        ["node.hostname == lam"]


def test_docker_control_resolve_image_never_flag():
    from koyracloud.docker_ctl import CLIDockerControl
    calls = []
    dc = CLIDockerControl(resolve_image_never=True)
    dc._stream = lambda args: calls.append(args) or iter(())
    list(dc.deploy("demo", {"services": {}}))
    assert any("--resolve-image=never" in a for a in calls)


# --- manifest: workers / cron / redis ---------------------------------------
WORKERS_MANIFEST = """
name: app
runtime: python
start: uvicorn app:app
port: 8000
redis: true
workers:
  - name: events
    start: python -m app.worker
    replicas: 2
    cpu: "0.25"
    memory: 128M
cron:
  - name: nightly
    schedule: "0 2 * * *"
    command: python -m app.jobs.nightly
"""


def test_parse_manifest_workers_cron_redis():
    m = parse_manifest(WORKERS_MANIFEST)
    assert m.redis is True
    assert len(m.workers) == 1 and m.workers[0].name == "events"
    assert m.workers[0].replicas == 2 and m.workers[0].cpu == "0.25"
    assert len(m.cron) == 1 and m.cron[0].schedule == "0 2 * * *"


def test_parse_manifest_defaults_no_background():
    m = parse_manifest("name: x\nstart: y\nport: 8000\n")
    assert m.redis is False and m.workers == [] and m.cron == []


def test_parse_manifest_worker_name_reserved_web():
    with pytest.raises(Exception):
        parse_manifest("name: x\nstart: y\nworkers: [{name: web, start: z}]\n")


def test_parse_manifest_worker_name_must_be_dns_label():
    with pytest.raises(Exception):
        parse_manifest("name: x\nstart: y\nworkers: [{name: Events, start: z}]\n")


def test_parse_manifest_duplicate_proc_names_rejected():
    text = ("name: x\nstart: y\n"
            "workers: [{name: dup, start: z}]\n"
            "cron: [{name: dup, schedule: '* * * * *', command: c}]\n")
    with pytest.raises(Exception):
        parse_manifest(text)


def test_parse_manifest_bad_cron_schedule():
    with pytest.raises(Exception):
        parse_manifest("name: x\nstart: y\n"
                       "cron: [{name: j, schedule: 'not-a-cron', command: c}]\n")


def test_parse_manifest_empty_worker_start():
    with pytest.raises(Exception):
        parse_manifest("name: x\nstart: y\nworkers: [{name: w, start: '   '}]\n")


# --- stack_render: workers + redis ------------------------------------------
def test_render_stack_worker_service():
    m = parse_manifest(WORKERS_MANIFEST)
    stack = render_stack(m, app_name="app", image="img", env_overrides={},
                         secret_values={}, settings=_settings(),
                         redis_url="redis://app-app:pw@redis:6379/0")
    assert set(stack["services"]) == {"app", "app-events"}
    w = stack["services"]["app-events"]
    assert w["image"] == "img"
    assert w["command"] == ["sh", "-c", "python -m app.worker"]
    assert w["healthcheck"] == {"disable": True}  # also not the one of the image
    assert "labels" not in w["deploy"]            # no Traefik router
    assert w["deploy"]["replicas"] == 2
    assert w["deploy"]["resources"]["limits"]["cpus"] == "0.25"
    assert w["environment"]["REDIS_URL"] == "redis://app-app:pw@redis:6379/0"


def test_render_stack_redis_url_injected_into_web():
    m = parse_manifest(WORKERS_MANIFEST)
    stack = render_stack(m, app_name="app", image="img", env_overrides={},
                         secret_values={}, settings=_settings(),
                         redis_url="redis://u:p@redis:6379/0")
    assert stack["services"]["app"]["environment"]["REDIS_URL"] == "redis://u:p@redis:6379/0"


def test_render_stack_no_redis_no_url():
    m = parse_manifest("name: app\nstart: y\nport: 8000\n")
    stack = render_stack(m, app_name="app", image="img", env_overrides={},
                         secret_values={}, settings=_settings())
    assert "REDIS_URL" not in stack["services"]["app"]["environment"]


def test_render_stack_worker_shares_persist_volumes():
    text = ("name: app\nstart: y\nport: 8000\npersist: [data]\n"
            "workers: [{name: w, start: run}]\n")
    m = parse_manifest(text)
    stack = render_stack(m, app_name="app", image="img", env_overrides={},
                         secret_values={}, settings=_settings())
    assert stack["services"]["app-w"]["volumes"] == ["koyra-app-data:/app/data"]


def test_render_stack_multi_host_rule():
    m = parse_manifest(VALID)
    stack = render_stack(m, app_name="demo", image="img", env_overrides={}, secret_values={},
                         settings=_settings(), hosts=["a.example.com", "b.example.com"])
    labels = stack["services"]["demo"]["deploy"]["labels"]
    rule = next(lbl for lbl in labels if ".rule=" in lbl)
    assert "Host(`a.example.com`) || Host(`b.example.com`)" in rule


def test_render_stack_splits_saas_and_apps_routers():
    # The in-zone auto-subdomain keeps the Let's Encrypt resolver; a custom
    # (Cloudflare-for-SaaS) host gets its OWN router with TLS but no resolver —
    # CF terminates its TLS at the edge, so Traefik must not ACME-mint for it.
    m = parse_manifest(VALID)
    stack = render_stack(m, app_name="demo", image="img",
                         env_overrides={}, secret_values={}, settings=_settings(),
                         hosts=["demo.apps.example.com", "shop.example.com"])
    labels = stack["services"]["demo"]["deploy"]["labels"]
    apps_rule = next(lbl for lbl in labels if lbl.startswith("traefik.http.routers.koyra-demo.rule="))
    assert "Host(`demo.apps.example.com`)" in apps_rule and "shop.example.com" not in apps_rule
    assert any("routers.koyra-demo.tls.certresolver=letsencrypt" in lbl for lbl in labels)
    saas_rule = next(lbl for lbl in labels if lbl.startswith("traefik.http.routers.koyra-demo-saas.rule="))
    assert "Host(`shop.example.com`)" in saas_rule and "apps.example.com" not in saas_rule
    assert not any("koyra-demo-saas.tls.certresolver" in lbl for lbl in labels)
    assert any("routers.koyra-demo-saas.tls=true" in lbl for lbl in labels)
    # both routers share the one service definition carrying the app port
    assert any("services.koyra-demo.loadbalancer.server.port=8000" in lbl for lbl in labels)
    assert any("routers.koyra-demo-saas.service=koyra-demo" in lbl for lbl in labels)


def test_render_stack_custom_only_host_has_no_certresolver():
    m = parse_manifest(VALID)
    stack = render_stack(m, app_name="demo", image="img",
                         env_overrides={}, secret_values={}, settings=_settings(),
                         hosts=["shop.example.com"])
    labels = stack["services"]["demo"]["deploy"]["labels"]
    assert not any("certresolver" in lbl for lbl in labels)
    assert any("Host(`shop.example.com`)" in lbl for lbl in labels)


def test_render_stack_apps_domain_proxied_skips_certresolver():
    # When apps_domain is fronted by a TLS-terminating proxy, even the in-zone
    # auto-subdomain must NOT carry a Let's Encrypt resolver — the edge serves it.
    from dataclasses import replace
    s = replace(_settings(), apps_domain_proxied=True)
    m = parse_manifest(VALID)
    stack = render_stack(m, app_name="demo", image="img",
                         env_overrides={}, secret_values={}, settings=s,
                         hosts=["demo.apps.example.com"])
    labels = stack["services"]["demo"]["deploy"]["labels"]
    assert not any("certresolver" in lbl for lbl in labels)
    assert any("routers.koyra-demo.tls=true" in lbl for lbl in labels)
    assert any("Host(`demo.apps.example.com`)" in lbl for lbl in labels)


def test_render_stack_resource_limits_default_and_override():
    s = _settings()
    m = parse_manifest(VALID)
    lim = render_stack(m, app_name="demo", image="img",
                       env_overrides={}, secret_values={}, settings=s
                       )["services"]["demo"]["deploy"]["resources"]["limits"]
    assert lim == {"cpus": s.default_cpu, "memory": s.default_memory}
    m2 = parse_manifest("name: x\nstart: y\nport: 8000\ncpu: '0.25'\nmemory: 128M\n")
    lim2 = render_stack(m2, app_name="x", image="img",
                        env_overrides={}, secret_values={}, settings=s
                        )["services"]["x"]["deploy"]["resources"]["limits"]
    assert lim2 == {"cpus": "0.25", "memory": "128M"}


def test_db_backup_once_and_prune(tmp_path):
    src = tmp_path / "koyracloud.db"
    sqlite3.connect(str(src)).execute("create table t(x)")
    bdir = tmp_path / "backups"
    for i in range(5):
        backup.backup_once(src, bdir, keep=3, stamp=f"2026010{i}-000000")
    files = sorted(bdir.glob("koyracloud-*.db"))
    assert len(files) == 3                       # pruned to keep=3
    assert files[0].name == "koyracloud-20260102-000000.db"  # oldest kept


def test_sqlite_file_parsing():
    assert str(backup.sqlite_file("sqlite:////data/koyracloud.db")) == "/data/koyracloud.db"
    assert backup.sqlite_file("postgresql://x/y") is None


def test_services_overview_cached(monkeypatch):
    from koyracloud import docker_ctl

    calls = []

    class _R:
        stdout, returncode = "koyra-web_web\t1/1\n", 0

    def fake_run(*a, **k):
        calls.append(1)
        return _R()

    monkeypatch.setattr(docker_ctl.subprocess, "run", fake_run)
    d = docker_ctl.CLIDockerControl()
    assert d.services_overview() == {"koyra-web_web": {"running": 1, "desired": 1}}
    d.services_overview()  # within 5s TTL -> served from cache
    assert len(calls) == 1
    # past the TTL it re-shells
    monkeypatch.setattr(docker_ctl.time, "monotonic", lambda: d._overview_ts + 6)
    d.services_overview()
    assert len(calls) == 2


def test_backup_dir_for():
    db = Path("/data/koyracloud.db")
    assert backup.backup_dir_for(db) == Path("/data/backups")
    assert backup.backup_dir_for(db, "/mnt/offsite") == Path("/mnt/offsite")


def test_restore_round_trip(tmp_path):
    db = tmp_path / "koyracloud.db"
    sqlite3.connect(str(db)).execute("create table t(x)")
    bdir = tmp_path / "backups"
    snap = backup.backup_once(db, bdir, keep=3, stamp="20260101-000000")
    # mutate the live DB, then a stale WAL sidecar that must be dropped on restore
    sqlite3.connect(str(db)).execute("drop table t")
    db.with_name(db.name + "-wal").write_bytes(b"stale")
    assert backup.latest_backup(bdir) == snap
    backup.restore(db, snap)
    assert not db.with_name(db.name + "-wal").exists()
    # restored snapshot still has table t
    rows = sqlite3.connect(str(db)).execute(
        "select name from sqlite_master where name='t'").fetchall()
    assert rows == [("t",)]


def _db(path, rows=0):
    con = sqlite3.connect(str(path))
    con.execute("create table t(x)")
    con.executemany("insert into t values(?)", [("x" * 500,)] * rows)
    con.commit()
    con.close()
    return path


@pytest.mark.parametrize("damage", ["empty", "truncated", "garbage"])
def test_restore_refuses_a_bad_snapshot_and_keeps_the_live_db(tmp_path, monkeypatch, capsys, damage):
    db = _db(tmp_path / "koyracloud.db", rows=200)
    snap = backup.backup_once(db, tmp_path / "backups", keep=3)
    good, whole = db.read_bytes(), snap.read_bytes()
    snap.write_bytes({"empty": b"", "truncated": whole[:len(whole) // 2],
                      "garbage": b"not a database " * 1000}[damage])
    with pytest.raises(ValueError):
        backup.restore(db, snap)
    monkeypatch.setenv("DB_URL", f"sqlite:///{db}")
    assert backup._main(["restore"]) == 1 and "unchanged" in capsys.readouterr().err
    assert db.read_bytes() == good
    assert not list(tmp_path.glob("*.restoring"))


def test_restore_refuses_the_live_db_itself(tmp_path):
    db = _db(tmp_path / "koyracloud.db")
    wal = db.with_name(db.name + "-wal")
    wal.write_bytes(b"recent commits")
    with pytest.raises(ValueError, match="live database"):
        backup.restore(db, tmp_path / "." / db.name)
    assert wal.exists()


def test_restore_says_so_when_only_the_sidecar_cleanup_failed(tmp_path, monkeypatch, capsys):
    db = _db(tmp_path / "koyracloud.db")
    backup.backup_once(db, tmp_path / "backups", keep=3)
    db.with_name(db.name + "-wal").mkdir()        # cannot be unlinked
    monkeypatch.setenv("DB_URL", f"sqlite:///{db}")
    assert backup._main(["restore"]) == 1
    err = capsys.readouterr().err
    assert "was replaced" in err and "unchanged" not in err


def test_restore_follows_a_symlinked_db(tmp_path):
    (tmp_path / "disk").mkdir()
    real = _db(tmp_path / "disk" / "real.db", rows=1)
    link = tmp_path / "koyracloud.db"
    link.symlink_to(real)
    snap = backup.backup_once(link, tmp_path / "backups", keep=3)
    con = sqlite3.connect(str(real))
    con.execute("delete from t")
    con.commit()
    con.close()
    backup.restore(link, snap)
    assert link.is_symlink()
    assert sqlite3.connect(str(real)).execute("select count(*) from t").fetchone() == (1,)


def test_backup_age_survives_a_restart(tmp_path):
    db, bdir = _db(tmp_path / "koyracloud.db"), tmp_path / "backups"
    snap = backup.backup_once(db, bdir, keep=3)
    os.utime(snap, (time.time() - 90000,) * 2)
    loop = backup.BackupLoop(db, bdir, interval_s=43200, keep=3)
    loop.load_existing()
    assert loop.age_seconds() >= 90000 and loop.snapshots == 1


def test_backup_fails_when_the_backup_disk_is_not_mounted(tmp_path, capsys):
    db, bdir = _db(tmp_path / "koyracloud.db"), tmp_path / "backups"
    assert backup.BackupLoop(db, bdir, 43200, 3).tick()
    disk = bdir.rename(tmp_path / "unmounted")
    bdir.mkdir()                                  # the bare mount point, with a
    hidden = bdir / "koyracloud-20250101-000000.db"   # snapshot from an old outage
    hidden.write_bytes(b"x")

    loop = backup.BackupLoop(db, bdir, 43200, 3)  # as after a reboot
    os.utime(loop.record, (time.time() - 90000,) * 2)
    loop.load_existing()
    assert not loop.tick() and "is its disk mounted" in capsys.readouterr().out
    assert loop.age_seconds() >= 90000 and loop.snapshots == 0
    assert list(bdir.iterdir()) == [hidden]       # nothing written under the mount

    hidden.unlink()
    bdir.rmdir()
    disk.rename(bdir)                             # mounted again
    assert loop.tick() and loop.snapshots >= 1 and loop.age_seconds() < 60

    # A newly configured directory starts empty, and that is fine.
    assert backup.BackupLoop(db, tmp_path / "new", 43200, 3).tick()


def test_unwritable_record_does_not_fail_a_good_backup(tmp_path, capsys):
    db, bdir = _db(tmp_path / "koyracloud.db"), tmp_path / "backups"
    loop = backup.BackupLoop(db, bdir, 43200, 3)
    loop.record.with_name(loop.record.name + ".tmp").mkdir()   # write fails
    assert loop.tick() and loop.tick() and loop.age_seconds() < 60
    assert "could not write" in capsys.readouterr().out


def test_backup_goes_on_when_the_recorded_snapshot_was_pruned(tmp_path):
    db, bdir = _db(tmp_path / "koyracloud.db"), tmp_path / "backups"
    loop = backup.BackupLoop(db, bdir, 43200, keep=1)
    old = backup.backup_once(db, bdir, keep=1, stamp="20260101-000000")
    loop._write_record(old)
    backup.backup_once(db, bdir, keep=1, stamp="20260102-000000")   # record not updated
    assert not old.exists() and loop.tick()


def test_restart_waits_until_the_next_backup_is_due(tmp_path):
    db, bdir = _db(tmp_path / "koyracloud.db"), tmp_path / "backups"

    def restart():
        loop = backup.BackupLoop(db, bdir, 43200, 3)
        loop.load_existing()
        return loop

    assert restart()._first_wait() == 0                  # no backup yet
    first = restart()
    assert first.tick()
    os.utime(first.record, (time.time() - 40000,) * 2)
    assert 3100 < restart()._first_wait() <= 3200        # the age carries over
    os.utime(first.record, (time.time() - 50000,) * 2)
    assert restart()._first_wait() == 0                  # overdue
    os.utime(first.record, (time.time() + 9000,) * 2)
    assert restart()._first_wait() == 0                  # the clock is wrong
    os.utime(first.record)
    snap = backup.latest_backup(bdir)
    whole = snap.read_bytes()
    snap.write_bytes(whole[:100])
    assert restart()._first_wait() == 0                  # cut short by a power loss
    snap.write_bytes(whole)
    assert restart()._first_wait() > 0
    bdir.rename(tmp_path / "unmounted")
    assert restart()._first_wait() == 0                  # disk gone: say so now


def test_run_makes_no_backup_right_after_a_restart(tmp_path):
    db, bdir = _db(tmp_path / "koyracloud.db"), tmp_path / "backups"
    assert backup.BackupLoop(db, bdir, 43200, 3).tick()
    loop = backup.BackupLoop(db, bdir, 43200, 3)
    loop.tick = lambda: pytest.fail("backed up too early")
    loop._stop.wait = lambda _: loop._stop.set()
    loop.run()


def test_prune_never_deletes_the_snapshot_just_written(tmp_path):
    db, bdir = _db(tmp_path / "koyracloud.db"), tmp_path / "backups"
    backup.backup_once(db, bdir, keep=1, stamp="20990101-000000")   # clock was ahead
    assert backup.backup_once(db, bdir, keep=1, stamp="20260101-000000").exists()


def test_undeletable_old_snapshot_does_not_fail_the_backup(tmp_path, capsys):
    db, bdir = _db(tmp_path / "koyracloud.db"), tmp_path / "backups"
    (bdir / "koyracloud-20250101-000000.db").mkdir(parents=True)   # cannot be unlinked
    loop = backup.BackupLoop(db, bdir, interval_s=43200, keep=1)
    assert loop.tick() and loop.age_seconds() < 60
    assert "could not delete old snapshot" in capsys.readouterr().out


def test_backup_leaves_no_partial_or_sidecar_files(tmp_path):
    db, bdir = _db(tmp_path / "koyracloud.db"), tmp_path / "backups"
    con = sqlite3.connect(str(db))
    con.execute("PRAGMA journal_mode=WAL")      # as the live DB runs
    con.close()
    bdir.mkdir()
    (bdir / "koyracloud-20250101-000000.db.part").write_bytes(b"killed half-way")
    snap = backup.backup_once(db, bdir, keep=3)
    assert [p.name for p in bdir.iterdir()] == [snap.name]


def test_failed_backup_is_logged_and_keeps_old_snapshots(tmp_path, monkeypatch, capsys):
    db, bdir = _db(tmp_path / "koyracloud.db"), tmp_path / "backups"
    loop = backup.BackupLoop(db, bdir, interval_s=43200, keep=1)
    assert loop.tick() and loop.snapshots == 1
    loop._since -= 1000

    def bad(_):
        raise ValueError("damaged")
    monkeypatch.setattr(backup, "check_snapshot", bad)
    assert not loop.tick()
    assert "FAILED: ValueError: damaged" in capsys.readouterr().out
    assert loop.age_seconds() >= 1000            # the age keeps growing
    assert len(list(bdir.glob("koyracloud-*.db"))) == 1


def test_rate_limiter():
    from koyracloud.ratelimit import RateLimiter
    rl = RateLimiter(limit=2, window=60)
    assert rl.allow("ip", now=0) and rl.allow("ip", now=1)  # 2 allowed
    assert not rl.allow("ip", now=2)                        # 3rd blocked
    assert rl.allow("other", now=2)                         # different key ok
    assert rl.allow("ip", now=61)                           # next window resets


def test_deployer_lock_per_app():
    from koyracloud.config import Settings
    from koyracloud.deployer import Deployer
    d = Deployer(settings=Settings(), docker=None, crypto=None)
    assert d._lock_for(1) is d._lock_for(1)      # same app → same lock
    assert d._lock_for(1) is not d._lock_for(2)  # different app → different lock


def test_deploy_failure_appends_log_hint(env, monkeypatch):
    """A build failure whose output matches a known signature (here, the pnpm/
    node ERR_UNKNOWN_BUILTIN_MODULE case) gets a Hint: line appended after
    FAILED in the deploy log."""
    from koyracloud.models import App, Deploy

    def failing_build(tag, context_dir, build_args=None, dockerfile=None, flags=()):
        yield "Step 1/6 : FROM node:22-alpine"
        yield "ERR_UNKNOWN_BUILTIN_MODULE: node:sea"
        raise RuntimeError("`docker build` exited 1")

    monkeypatch.setattr(env["docker"], "image_build", failing_build)

    with env["db"].session() as s:
        app = App(name="lens-inventory", repo_url="https://github.com/o/r",
                  branch="main", owner_login="tester", subdomain_token="abc123")
        s.add(app)
        s.flush()
        dep = Deploy(app_id=app.id, ref="main", status="pending")
        s.add(dep)
        s.commit()
        deploy_id = dep.id

    env["deployer"].run_deploy(env["db"], deploy_id)

    with env["db"].session() as s:
        d = s.get(Deploy, deploy_id)
        assert d.status == "failed"
        assert "FAILED" in d.log
        assert "Hint: pnpm/node version mismatch" in d.log


def test_deploy_failure_without_signature_has_no_hint(env, monkeypatch):
    """A build failure that doesn't match any known signature gets no Hint:
    line — the heuristics shouldn't invent a hint from unrelated output."""
    from koyracloud.models import App, Deploy

    def failing_build(tag, context_dir, build_args=None, dockerfile=None, flags=()):
        yield "some unrelated build output"
        raise RuntimeError("boom")

    monkeypatch.setattr(env["docker"], "image_build", failing_build)

    with env["db"].session() as s:
        app = App(name="a", repo_url="https://github.com/o/r", branch="main",
                  owner_login="tester", subdomain_token="xyz789")
        s.add(app)
        s.flush()
        dep = Deploy(app_id=app.id, ref="main", status="pending")
        s.add(dep)
        s.commit()
        deploy_id = dep.id

    env["deployer"].run_deploy(env["db"], deploy_id)

    with env["db"].session() as s:
        d = s.get(Deploy, deploy_id)
        assert d.status == "failed"
        assert "Hint:" not in d.log


# --- deploy convergence ------------------------------------------------------
# `docker stack deploy` returns as soon as tasks are CREATED; a deploy is only
# live once the swarm service converges. These cover the wait + failure paths.

def _make_deploy(env, name="lens-inventory"):
    from koyracloud.models import App, Deploy
    with env["db"].session() as s:
        app = App(name=name, repo_url="https://github.com/o/r", branch="main",
                  owner_login="tester", subdomain_token="abc123")
        s.add(app)
        s.flush()
        dep = Deploy(app_id=app.id, ref="main", status="pending")
        s.add(dep)
        s.commit()
        return app.id, dep.id


def _fast_timeout(env, seconds=0):
    from dataclasses import replace
    env["deployer"].settings = replace(env["settings"],
                                       deploy_converge_timeout=seconds)


def test_deploy_waits_until_service_converges(env):
    """A task still Starting on the first poll must not be declared live; the
    deploy converges on a later poll and only then goes live."""
    from koyracloud.models import Deploy
    svc = "koyra-lens-inventory_lens-inventory"
    env["docker"].service_statuses[svc] = [
        {"exists": True, "running": 0, "desired": 1, "update_state": "",
         "errors": [], "tasks": [{"state": "Starting 1 second ago",
                                  "desired": "Running", "error": "", "node": "n1"}]},
        {"exists": True, "running": 1, "desired": 1, "update_state": "",
         "errors": [], "tasks": [{"state": "Running 1 second ago",
                                  "desired": "Running", "error": "", "node": "n1"}]},
    ]
    _, deploy_id = _make_deploy(env)
    env["deployer"].run_deploy(env["db"], deploy_id)
    with env["db"].session() as s:
        d = s.get(Deploy, deploy_id)
        assert d.status == "live"
        assert "waiting for the service to converge" in d.log
        assert "converged (1/1 running)" in d.log


def test_deploy_failed_when_task_rejected(env):
    """The real order-finder incident: every task Rejected by an NFS volume
    chown error, service stuck at 0/1 — the deploy must be FAILED and the log
    must carry the actual task error from `service ps --no-trunc`."""
    from koyracloud.models import Deploy
    _fast_timeout(env)
    lchown = ("failed to copy file info for /var/lib/docker/volumes/"
              "koyra-lens-inventory-data/_data: lchown: operation not permitted")
    env["docker"].service_statuses["koyra-lens-inventory_lens-inventory"] = {
        "exists": True, "running": 0, "desired": 1, "update_state": "",
        "errors": [lchown],
        "tasks": [{"state": "Rejected 2 seconds ago", "desired": "Running",
                   "error": lchown, "node": "n1"}]}
    _, deploy_id = _make_deploy(env)
    env["deployer"].run_deploy(env["db"], deploy_id)
    with env["db"].session() as s:
        d = s.get(Deploy, deploy_id)
        assert d.status == "failed"
        assert "lchown: operation not permitted" in d.log
        assert "did not converge" in d.log
        assert "deploy complete — live" not in d.log


def test_deploy_failed_when_swarm_gives_up_retrying(env):
    """Restart attempts exhausted (no task left with desired-state Running):
    fail immediately with the recorded task error — no need to sit out the
    full convergence timeout."""
    from koyracloud.models import Deploy
    env["docker"].service_statuses["koyra-lens-inventory_lens-inventory"] = {
        "exists": True, "running": 0, "desired": 1, "update_state": "",
        "errors": ["oci runtime error: exec: \"gunicorn\": not found"],
        "tasks": []}
    _, deploy_id = _make_deploy(env)
    env["deployer"].run_deploy(env["db"], deploy_id)
    with env["db"].session() as s:
        d = s.get(Deploy, deploy_id)
        assert d.status == "failed"
        assert "gave up retrying" in d.log
        assert "gunicorn" in d.log


def test_deploy_rollback_marks_failed_and_keeps_prior_live(env):
    """Swarm rolled this update back (start-first update: the OLD task kept
    serving; replica count alone would look converged). The deploy must fail,
    say the previous deployment is still serving, and the prior live row must
    STAY live — it really is what's running."""
    from koyracloud.models import Deploy
    app_id, d1 = _make_deploy(env)
    env["deployer"].run_deploy(env["db"], d1)

    svc = "koyra-lens-inventory_lens-inventory"
    old_task = {"state": "Running 5 minutes ago", "desired": "Running",
                "error": "", "node": "n1",
                "image": "reg:5000/koyra-app-lens-inventory:00000000-old"}
    env["docker"].service_statuses[svc] = [
        {"exists": True, "running": 1, "desired": 1, "update_state": "updating",
         "errors": ["task: non-zero exit (1)"], "tasks": [old_task]},
        {"exists": True, "running": 1, "desired": 1,
         "update_state": "rollback_completed",
         "errors": ["task: non-zero exit (1)"], "tasks": [old_task]},
    ]
    with env["db"].session() as s:
        dep = Deploy(app_id=app_id, ref="main", status="pending")
        s.add(dep)
        s.commit()
        d2 = dep.id
    env["deployer"].run_deploy(env["db"], d2)
    with env["db"].session() as s:
        assert s.get(Deploy, d2).status == "failed"
        assert "previous deployment is still running" in s.get(Deploy, d2).log
        assert s.get(Deploy, d1).status == "live"  # NOT superseded


def test_deploy_waits_for_worker_services_too(env):
    """Workers are one swarm service each — a worker that never starts must
    fail the deploy even when the web service converged."""
    from koyracloud.models import Deploy

    def cloner(repo_url, ref, token, dest: Path) -> str:
        (dest / ".paas").mkdir(parents=True, exist_ok=True)
        (dest / ".paas" / "app.yaml").write_text(
            "name: lens-inventory\nruntime: python\nport: 8000\n"
            "start: uvicorn app:app\n"
            "workers:\n  - name: poller\n    start: python poll.py\n")
        return "deadbeefcafef00dba5eba11c0ffee0011223344"

    env["deployer"].cloner = cloner
    _fast_timeout(env)
    env["docker"].service_statuses["koyra-lens-inventory_lens-inventory-poller"] = {
        "exists": True, "running": 0, "desired": 1, "update_state": "",
        "errors": ["exec: \"python\": executable file not found"],
        "tasks": [{"state": "Failed 1 second ago", "desired": "Running",
                   "error": "exec: \"python\": executable file not found",
                   "node": "n1"}]}
    _, deploy_id = _make_deploy(env)
    env["deployer"].run_deploy(env["db"], deploy_id)
    with env["db"].session() as s:
        d = s.get(Deploy, deploy_id)
        assert d.status == "failed"
        assert "lens-inventory-poller" in d.log
        assert "executable file not found" in d.log


def test_deploy_dockerfile_healthcheck_alpine_hint_appended(env, monkeypatch):
    """A successful deploy of an own-Dockerfile app with healthcheck: set and
    an alpine final stage lacking python3 gets a Hint: line in the log — this
    is the pre-flight case, so unlike the build_hints cases it fires even
    though the deploy itself succeeds (status ends up 'live')."""
    from koyracloud.models import App, Deploy

    def cloner(repo_url, ref, token, dest: Path) -> str:
        (dest / ".paas").mkdir(parents=True, exist_ok=True)
        (dest / ".paas" / "app.yaml").write_text(
            "name: alpine-app\nruntime: dockerfile\ndockerfile: Dockerfile\n"
            "port: 3000\nhealthcheck: /health\n")
        (dest / "Dockerfile").write_text(
            "FROM node:22-alpine\nCMD [\"node\", \"server.js\"]\n")
        return "deadbeefcafef00dba5eba11c0ffee0011223344"

    monkeypatch.setattr(env["deployer"], "cloner", cloner)

    with env["db"].session() as s:
        app = App(name="alpine-app", repo_url="https://github.com/o/r",
                  branch="main", owner_login="tester", subdomain_token="alp123")
        s.add(app)
        s.flush()
        dep = Deploy(app_id=app.id, ref="main", status="pending")
        s.add(dep)
        s.commit()
        deploy_id = dep.id

    env["deployer"].run_deploy(env["db"], deploy_id)

    with env["db"].session() as s:
        d = s.get(Deploy, deploy_id)
        assert d.status == "live"
        assert "Hint: healthcheck is set" in d.log


def test_deploy_dockerfile_healthcheck_python3_present_no_hint(env, monkeypatch):
    """Same as above, but the final stage installs python3 — no Hint: line,
    proving the pre-flight check doesn't fire unconditionally on every
    own-Dockerfile + healthcheck deploy."""
    from koyracloud.models import App, Deploy

    def cloner(repo_url, ref, token, dest: Path) -> str:
        (dest / ".paas").mkdir(parents=True, exist_ok=True)
        (dest / ".paas" / "app.yaml").write_text(
            "name: alpine-app-ok\nruntime: dockerfile\ndockerfile: Dockerfile\n"
            "port: 3000\nhealthcheck: /health\n")
        (dest / "Dockerfile").write_text(
            "FROM node:22-alpine\nRUN apk add --no-cache python3\n"
            "CMD [\"node\", \"server.js\"]\n")
        return "deadbeefcafef00dba5eba11c0ffee0011223344"

    monkeypatch.setattr(env["deployer"], "cloner", cloner)

    with env["db"].session() as s:
        app = App(name="alpine-app-ok", repo_url="https://github.com/o/r",
                  branch="main", owner_login="tester", subdomain_token="alp456")
        s.add(app)
        s.flush()
        dep = Deploy(app_id=app.id, ref="main", status="pending")
        s.add(dep)
        s.commit()
        deploy_id = dep.id

    env["deployer"].run_deploy(env["db"], deploy_id)

    with env["db"].session() as s:
        d = s.get(Deploy, deploy_id)
        assert d.status == "live"
        assert "Hint:" not in d.log


def test_render_stack_healthcheck_optional():
    m = parse_manifest("name: x\nstart: y\nport: 9000\n")  # no healthcheck
    stack = render_stack(m, app_name="x", image="img",
                         env_overrides={}, secret_values={}, settings=_settings())
    assert "healthcheck" not in stack["services"]["x"]


# --- cloudflare (for SaaS custom hostnames) ---------------------------------
class _FakeCFResp:
    def __init__(self, status_code, body):
        self.status_code = status_code
        self._body = body

    def json(self):
        return self._body


class _FakeCFClient:
    """Pops one queued (status_code, json_body) per request; records calls."""
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def request(self, method, url, headers=None, json=None, params=None):
        self.calls.append((method, url, headers, json, params))
        return _FakeCFResp(*self.responses.pop(0))

    def close(self):
        pass


def test_customer_records_pure():
    from koyracloud import cloudflare
    recs = cloudflare.customer_records("shop.example.com", "origin.example.com", "abc123")
    assert recs[0] == {"type": "CNAME", "name": "shop.example.com",
                       "value": "origin.example.com"}
    assert recs[1] == {"type": "CNAME", "name": "_acme-challenge.shop.example.com",
                       "value": "shop.example.com.abc123.dcv.cloudflare.com"}


def test_customer_records_traffic_only_without_dcv():
    from koyracloud import cloudflare
    recs = cloudflare.customer_records("shop.example.com", "origin.example.com", "")
    assert len(recs) == 1 and recs[0]["name"] == "shop.example.com"


def test_cloudflare_noop_when_unconfigured():
    from koyracloud import cloudflare
    cf = cloudflare.Cloudflare(Settings(cloudflare_api_token="", cloudflare_zone_id=""))
    assert cf.configured is False
    assert cf.create_custom_hostname("shop.example.com") is None
    assert cf.get_custom_hostname("ch_1") is None
    assert cf.delete_custom_hostname("ch_1") is False
    assert cf.dcv_uuid() == ""


def test_cloudflare_create_custom_hostname():
    from koyracloud import cloudflare
    fc = _FakeCFClient([
        (200, {"success": True, "result": []}),   # GET ?hostname= → none exists yet
        (200, {"success": True, "result": {       # POST → created
            "id": "ch_1", "status": "pending",
            "ssl": {"status": "pending_validation"},
            "ownership_verification": {"type": "txt", "name": "_cf", "value": "v"}}})])
    s = Settings(cloudflare_api_token="tok", cloudflare_zone_id="zoneid")
    cf = cloudflare.Cloudflare(s, client=fc)
    out = cf.create_custom_hostname("shop.example.com")
    assert out["id"] == "ch_1"
    assert out["status"] == "pending"
    assert out["ssl_status"] == "pending_validation"
    # checks existence first, then POSTs the create
    assert fc.calls[0][0] == "GET" and fc.calls[0][4] == {"hostname": "shop.example.com"}
    method, url, headers, body, _ = fc.calls[1]
    assert method == "POST" and url.endswith("/zones/zoneid/custom_hostnames")
    assert headers["Authorization"] == "Bearer tok"
    assert body["hostname"] == "shop.example.com"
    assert body["ssl"]["method"] == "txt" and body["ssl"]["type"] == "dv"


def test_cloudflare_create_adopts_existing():
    """Idempotent: when CF already has the hostname, adopt its id, don't POST."""
    from koyracloud import cloudflare
    fc = _FakeCFClient([(200, {"success": True, "result": [
        {"id": "ch_existing", "status": "active", "ssl": {"status": "active"}}]})])
    s = Settings(cloudflare_api_token="tok", cloudflare_zone_id="zoneid")
    cf = cloudflare.Cloudflare(s, client=fc)
    out = cf.create_custom_hostname("shop.example.com")
    assert out["id"] == "ch_existing" and out["status"] == "active"
    assert len(fc.calls) == 1 and fc.calls[0][0] == "GET"  # adopted; no POST


def test_cloudflare_error_returns_none():
    from koyracloud import cloudflare
    fc = _FakeCFClient([
        (200, {"success": True, "result": []}),                    # GET → none
        (400, {"success": False, "errors": [{"message": "bad"}]})])  # POST fails
    s = Settings(cloudflare_api_token="tok", cloudflare_zone_id="zoneid")
    cf = cloudflare.Cloudflare(s, client=fc)
    assert cf.create_custom_hostname("shop.example.com") is None


def test_cloudflare_get_custom_hostname():
    from koyracloud import cloudflare
    fc = _FakeCFClient([(200, {"success": True, "result": {
        "id": "ch_1", "status": "active", "ssl": {"status": "active"}}})])
    s = Settings(cloudflare_api_token="tok", cloudflare_zone_id="zoneid")
    cf = cloudflare.Cloudflare(s, client=fc)
    out = cf.get_custom_hostname("ch_1")
    assert out["status"] == "active" and out["ssl_status"] == "active"
    method, url, *_ = fc.calls[0]
    assert method == "GET" and url.endswith("/custom_hostnames/ch_1")


def test_cloudflare_delete_custom_hostname():
    from koyracloud import cloudflare
    fc = _FakeCFClient([(200, {"success": True, "result": {"id": "ch_1"}})])
    s = Settings(cloudflare_api_token="tok", cloudflare_zone_id="zoneid")
    cf = cloudflare.Cloudflare(s, client=fc)
    assert cf.delete_custom_hostname("ch_1") is True
    method, url, *_ = fc.calls[0]
    assert method == "DELETE" and url.endswith("/custom_hostnames/ch_1")


def test_cloudflare_dcv_uuid_cached():
    from koyracloud import cloudflare
    fc = _FakeCFClient([(200, {"success": True, "result": {"uuid": "bc21f3"}})])
    s = Settings(cloudflare_api_token="tok", cloudflare_zone_id="zoneid")
    cf = cloudflare.Cloudflare(s, client=fc)
    assert cf.dcv_uuid() == "bc21f3"
    assert cf.dcv_uuid() == "bc21f3"  # cached — no second API call
    assert len(fc.calls) == 1


def test_migrate_adds_domain_cert_ownership_columns(tmp_path):
    # Simulates the prod upgrade: an existing domain_certs table without the
    # ownership columns must be ALTERed in place (create_all never alters).
    from sqlalchemy import create_engine, inspect, text

    from koyracloud.db import Database
    url = f"sqlite:///{tmp_path / 'm.db'}"
    seed = create_engine(url)
    with seed.begin() as c:
        c.execute(text("CREATE TABLE apps (id INTEGER PRIMARY KEY, owner_login VARCHAR)"))
        c.execute(text("CREATE TABLE domain_certs (domain_id INTEGER PRIMARY KEY, "
                       "cf_hostname_id VARCHAR, ssl_status VARCHAR, ownership_status VARCHAR, "
                       "dcv_target VARCHAR, last_checked DATETIME)"))
    db = Database(url)
    db._migrate()
    cols = {col["name"] for col in inspect(db.engine).get_columns("domain_certs")}
    assert "ownership_name" in cols and "ownership_value" in cols
    db._migrate()  # idempotent — second run is a no-op


# --- webhook deploy_target (push + workflow_run) ----------------------------
def test_deploy_target_push():
    from koyracloud import webhooks
    assert webhooks.deploy_target("push", {
        "repository": {"full_name": "Owner/Repo"}, "ref": "refs/heads/main",
        "after": "abc123"}) == ("owner/repo", "main", "abc123")
    # a tag push doesn't deploy
    assert webhooks.deploy_target("push", {
        "repository": {"full_name": "o/r"}, "ref": "refs/tags/v1"}) is None


def test_deploy_target_workflow_run():
    from koyracloud import webhooks
    ok = {"action": "completed", "repository": {"full_name": "O/R"},
          "workflow_run": {"conclusion": "success", "head_branch": "main",
                           "head_sha": "deadbeef"}}
    assert webhooks.deploy_target("workflow_run", ok) == ("o/r", "main", "deadbeef")
    # failed CI does NOT deploy
    bad = {"action": "completed", "repository": {"full_name": "o/r"},
           "workflow_run": {"conclusion": "failure", "head_branch": "main"}}
    assert webhooks.deploy_target("workflow_run", bad) is None
    # in-progress run does NOT deploy
    pending = {"action": "requested", "repository": {"full_name": "o/r"},
               "workflow_run": {"head_branch": "main"}}
    assert webhooks.deploy_target("workflow_run", pending) is None
    assert webhooks.deploy_target("ping", {}) is None


# --- manifest: dockerfile runtime -------------------------------------------
def test_manifest_dockerfile_runtime_needs_no_start():
    m = parse_manifest("name: x\nruntime: dockerfile\nport: 8000\n")
    assert m.uses_dockerfile is True
    m2 = parse_manifest("name: y\ndockerfile: docker/Dockerfile\nport: 3000\n")
    assert m2.uses_dockerfile is True and m2.dockerfile == "docker/Dockerfile"
    m3 = parse_manifest("name: z\nstart: run\nport: 8000\n")
    assert m3.uses_dockerfile is False


# --- startup crypto guards (#95) -------------------------------------------

def _startup_settings(tmp_path, **over):
    """Settings for a control plane with no dev-login bypass."""
    from koyracloud.config import Settings
    base = dict(db_url=f"sqlite:///{tmp_path / 'k.db'}",
                nfs_base=str(tmp_path / "nfs"), build_dir=str(tmp_path / "b"),
                dev_login="", session_secret="a-real-secret",
                secret_key=generate_key())
    base.update(over)
    return Settings(**base)


def _make(settings):
    from conftest import FakeDocker, make_fake_cloner

    from koyracloud.app import create_app
    from koyracloud.db import Database
    from koyracloud.deployer import Deployer
    db = Database(settings.db_url)
    db.create_all()
    docker = FakeDocker()
    deployer = Deployer(settings=settings, docker=docker,
                        crypto=CryptoBox(settings.secret_key),
                        cloner=make_fake_cloner())
    return create_app(settings=settings, db=db, docker=docker,
                      deployer=deployer, run_async=False), db


def test_refuses_to_start_on_the_published_dev_session_secret(tmp_path):
    from koyracloud.config import DEV_SESSION_SECRET
    with pytest.raises(RuntimeError, match="KOYRA_SESSION_SECRET"):
        _make(_startup_settings(tmp_path, session_secret=DEV_SESSION_SECRET))


def test_refuses_to_start_on_an_empty_session_secret(tmp_path):
    # An empty key is the nastier case: itsdangerous accepts it silently.
    with pytest.raises(RuntimeError, match="KOYRA_SESSION_SECRET"):
        _make(_startup_settings(tmp_path, session_secret=""))


def test_dev_login_may_still_use_the_dev_session_secret(tmp_path):
    from koyracloud.config import DEV_SESSION_SECRET
    app, _ = _make(_startup_settings(tmp_path, dev_login="tester",
                                     session_secret=DEV_SESSION_SECRET))
    assert app is not None


def test_ephemeral_key_is_allowed_on_an_empty_db_but_warns(tmp_path, caplog):
    with caplog.at_level("WARNING"):
        app, _ = _make(_startup_settings(tmp_path, secret_key=""))
    assert app is not None
    assert "KOYRA_SECRET_KEY is empty" in caplog.text


def test_ephemeral_key_refuses_to_start_once_secrets_exist(tmp_path):
    from koyracloud.models import App, Secret
    settings = _startup_settings(tmp_path)
    _, db = _make(settings)                       # real key: boots fine
    with db.session() as s:
        s.add(App(name="a", repo_url="https://github.com/o/r", branch="main",
                  owner_login="operator"))
        s.commit()
        s.add(Secret(app_id=1, key="K", value_encrypted="x"))
        s.commit()
    # same DB, key now missing -> starting would silently orphan those secrets
    with pytest.raises(RuntimeError, match="already holds"):
        _make(_startup_settings(tmp_path, secret_key=""))


# --- runtime logs -----------------------------------------------------------
def test_service_logs_sorts_merged_tasks_newest_last(monkeypatch):
    """`docker service logs` merges dead tasks in unsorted, so the raw last
    line can be an hour old. We sort by timestamp and keep the newest `tail`."""
    from koyracloud import docker_ctl

    raw = "\n".join([
        "2026-09-05T12:21:16.000000000Z svc.1@noon    | old task A",
        "2026-09-05T13:03:11.000000000Z svc.1@noon    | live task",
        "2026-09-05T11:24:36.000000000Z svc.1@wow     | older task B",
        "2026-09-05T12:13:11.000000000Z svc.1@noon    | dead task C",
    ])
    monkeypatch.setattr(
        docker_ctl.subprocess, "run",
        lambda *a, **k: types.SimpleNamespace(returncode=0, stdout=raw, stderr=""))

    out = docker_ctl.CLIDockerControl().service_logs("svc", tail=3).splitlines()
    assert out[-1].endswith("live task")
    assert len(out) == 3                      # --tail is honoured, not per-task
    assert out == sorted(out)                 # chronological


def test_service_logs_error_passthrough(monkeypatch):
    from koyracloud import docker_ctl

    monkeypatch.setattr(
        docker_ctl.subprocess, "run",
        lambda *a, **k: types.SimpleNamespace(returncode=1, stdout="", stderr=""))
    assert "no logs yet" in docker_ctl.CLIDockerControl().service_logs("svc")


def test_service_logs_keeps_partial_output_when_docker_hangs(monkeypatch):
    """Non-follow `docker service logs` can hang on a service with shut-down
    tasks. Keep what was read instead of 500-ing the whole endpoint."""
    import subprocess as sp

    from koyracloud import docker_ctl

    partial = "\n".join([
        "2026-09-05T13:03:11.000000000Z svc.1@noon    | live task",
        "2026-09-05T12:13:11.000000000Z svc.1@wow     | dead task",
    ])

    def hang(*a, **k):
        raise sp.TimeoutExpired(cmd="docker", timeout=30, output=partial, stderr=None)

    monkeypatch.setattr(docker_ctl.subprocess, "run", hang)
    out = docker_ctl.CLIDockerControl().service_logs("svc", tail=400).splitlines()
    assert len(out) == 2
    assert out[-1].endswith("live task")


def test_service_logs_hang_with_bytes_and_no_stderr(monkeypatch):
    import subprocess as sp

    from koyracloud import docker_ctl

    def hang(*a, **k):
        raise sp.TimeoutExpired(cmd="docker", timeout=30,
                                output=b"2026-09-05T13:00:00.0Z svc | b\xff", stderr=None)

    monkeypatch.setattr(docker_ctl.subprocess, "run", hang)
    assert "svc" in docker_ctl.CLIDockerControl().service_logs("svc")


def test_parse_manifest_web_replicas():
    assert parse_manifest("name: app\nstart: y\n").replicas == 1
    assert parse_manifest("name: app\nstart: y\nreplicas: 2\n").replicas == 2
    with pytest.raises(Exception):
        parse_manifest("name: app\nstart: y\nreplicas: 0\n")


def test_render_stack_web_replicas_from_manifest():
    """Issue #112: the web service's count comes from the manifest, so a deploy
    keeps it instead of resetting a hand-scaled service to 1."""
    def web(text):
        stack = render_stack(parse_manifest(text), app_name="app", image="img",
                             env_overrides={}, secret_values={}, settings=_settings())
        return stack["services"]["app"]["deploy"]["replicas"]
    assert web("name: app\nstart: y\n") == 1
    assert web("name: app\nstart: y\nreplicas: 2\n") == 2


def test_service_status_returns_every_task(monkeypatch):
    """Issue #104: the deploy wait counts new-image tasks in this list against
    `desired`, so a list capped at 6 could never converge at 7 replicas."""
    from koyracloud import docker_ctl

    class _R:
        def __init__(self, out):
            self.stdout, self.returncode = out, 0

    def fake_run(cmd, **k):
        if "inspect" in cmd:
            return _R("8||completed")
        return _R("".join(f"Running 1 minute ago||Running||||n{i}||img:new\n" for i in range(8)))

    monkeypatch.setattr(docker_ctl.subprocess, "run", fake_run)
    st = docker_ctl.CLIDockerControl().service_status("koyra-app_app")
    assert st["desired"] == 8 and st["running"] == 8
    assert len(st["tasks"]) == 8


def test_failed_docker_command_does_not_quote_its_arguments():
    ctl = CLIDockerControl(docker_bin="false")   # every command exits 1
    with pytest.raises(RuntimeError) as e:
        list(ctl.image_build("img:1", ".", build_args={"API_KEY": "hunter2"}))
    assert "docker build" in str(e.value) and "exited 1" in str(e.value)
    assert "hunter2" not in str(e.value) and "API_KEY" not in str(e.value)


class _Resend:
    """Answers with each item in turn: a status code, or an exception to raise."""
    def __init__(self, *answers):
        self.answers, self.calls, self.keys = list(answers), 0, set()

    def post(self, url, headers=None, json=None):
        import httpx
        self.calls += 1
        self.keys.add(headers["Idempotency-Key"])
        a = self.answers.pop(0)
        if isinstance(a, Exception):
            raise a
        return httpx.Response(a, text="the reason")


def test_failed_email_is_logged_counted_and_cleared(caplog):
    from koyracloud import notifier
    s, stats = Settings(resend_api_key="re_test"), notifier.AlertStats()
    send = lambda c, **k: notifier.send_email(s, "to@x.com", "s", "b", client=c, stats=stats, alert=stats.begin(7, "x"), **k)  # noqa: E731
    assert send(_Resend(403)) is False
    assert stats.failed["email"] == 1 and stats.email_error(7) == "Resend answered 403"
    assert stats.email_error(8) == ""
    assert "403: the reason" in caplog.text and "re_test" not in caplog.text
    assert send(_Resend(200)) is True
    assert stats.failed["email"] == 1 and stats.email_error(7) == ""


def test_email_is_retried_only_when_that_can_help(monkeypatch):
    import httpx

    from koyracloud import notifier
    waits = []
    monkeypatch.setattr(notifier.time, "sleep", waits.append)
    s, stats = Settings(resend_api_key="re_test"), notifier.AlertStats()

    def run(*answers):
        waits.clear()
        c = _Resend(*answers)
        ok = notifier.notify(s, "to@x.com", "down", "app", client=c, stats=stats)
        assert len(c.keys) == 1             # one key, so Resend sends it once
        return ok, c.calls, list(waits)
    assert run(httpx.ConnectError("x"), 503, 200) == (True, 3, [10, 60])
    assert run(403) == (False, 1, [])
    assert run(429, 429, 429, 429) == (False, 4, [10, 60, 300])
    assert stats.failed["email"] == 2       # once per alert, not once per try


def test_an_older_alert_is_not_retried_after_a_newer_one(monkeypatch):
    from koyracloud import notifier
    s, stats = Settings(resend_api_key="re_test"), notifier.AlertStats()
    down = stats.begin(7, "uptime")
    other = stats.begin(7, "cron:nightly")
    monkeypatch.setattr(notifier.time, "sleep", lambda _: stats.begin(7, "uptime"))   # recovered
    c = _Resend(503, 200)
    assert notifier.notify(s, "to@x.com", "down", "app", client=c, stats=stats,
                           alert=down) is False
    assert c.calls == 1 and stats.is_newest(other)


def test_an_older_alert_does_not_hide_a_newer_result():
    from koyracloud import notifier
    stats = notifier.AlertStats()
    old, new = stats.begin(7, "deploy"), stats.begin(7, "uptime")
    stats.record("email", "", new)
    stats.record("email", "Resend answered 503", old)
    assert stats.email_error(7) == "" and stats.failed["email"] == 1


def test_cron_emails():
    from koyracloud import notifier
    subj, body = notifier.render_event("cron_failed", "app", "nightly <x> (exit code 3)")
    assert "cron job failed" in subj and "nightly &lt;x&gt; (exit code 3)" in body
    assert "works again" in notifier.render_event("cron_recovered", "app", "nightly")[0]
