"""An unknown manifest key is reported, not dropped without a word (#93)."""
from pathlib import Path

from koyracloud.manifest import parse_manifest, unknown_keys

TYPOS = """name: shop
start: y
crons: []
zzz: x
on: x
healtcheck: /
env: {ANY_NAME: 1x}
workers: [{name: w, start: s, replica: 5}]
cron: [{name: c, schedule: "* * * * *", command: s, tz: UTC}]
notify: {on_fail: "https://x"}
"""


def test_unknown_keys():
    got = unknown_keys(parse_manifest(TYPOS))
    assert got[:4] == [
        "unknown key 'crons' is ignored. Did you mean 'cron'?",
        "unknown key 'zzz' is ignored",
        "unknown key 'True' is ignored",
        "unknown key 'healtcheck' is ignored. Did you mean 'healthcheck'?"]
    assert got[4] == "unknown key 'workers.w.replica' is ignored. Did you mean 'replicas'?"
    assert got[5].startswith("unknown key 'cron.c.tz' is ignored")
    assert got[6] == "unknown key 'notify.on_fail' is ignored. Did you mean 'on_failure'?"
    assert len(got) == 7
    assert unknown_keys(parse_manifest("name: x\nstart: y\nworkers: [{name: w, start: s}]\n")) == []


def test_the_deploy_log_warns(client, env):
    def cloner(repo_url, ref, token, dest: Path):
        (dest / ".paas").mkdir(parents=True)
        (dest / ".paas" / "app.yaml").write_text("name: shop\nstart: y\nworker: [hunter2]\n")
        return "a" * 40
    env["deployer"].cloner = cloner
    app = client.post("/api/apps", json={"name": "shop", "repo_url": "https://github.com/acme/shop"}).json()["id"]
    did = client.post(f"/api/apps/{app}/deploys", json={}).json()["id"]
    got = client.get(f"/api/deploys/{did}/log").json()
    assert got["status"] == "live" and "unknown key 'worker' is ignored" in got["log"]
    assert "hunter2" not in got["log"]
