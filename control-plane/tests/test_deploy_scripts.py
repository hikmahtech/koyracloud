"""deploy/*.sh with a fake docker that only records its calls (#102)."""
import os
import subprocess
from pathlib import Path

import pytest
import yaml

DEPLOY = Path(__file__).resolve().parents[2] / "deploy"
FAKE = """#!/bin/sh
echo "$*" >> "$CALLS"
case "$*" in
  *"service inspect"*) [ -n "$LIVE" ] && echo "$LIVE" || exit 1 ;;
  *"{{.Name}}"*) echo node1 ;;
  *"LocalNodeState"*) echo active ;;
  *"ControlAvailable"*) echo true ;;
  *" load"*) cat > /dev/null ;;
esac
"""


@pytest.fixture
def run(tmp_path):
    (tmp_path / "docker").write_text(FAKE)
    (tmp_path / "docker").chmod(0o755)
    calls = tmp_path / "calls"

    def _run(script, live="", **env):
        calls.write_text("")
        r = subprocess.run(["bash", str(DEPLOY / script)], capture_output=True, text=True, timeout=60, env={
            "PATH": f"{tmp_path}:{os.environ['PATH']}", "CALLS": str(calls), "LIVE": live,
            "KOYRA_ENV_FILE": "/nonexistent", "KOYRA_CONTROL_NODE": "node1", "KOYRA_HOST": "h.test", **env})
        return r, calls.read_text()
    return _run


def test_deploy_builds_on_a_fresh_or_local_install(run):
    for live in ("", "koyracloud:local"):
        r, calls = run("deploy.sh", live=live)
        assert r.returncode == 0, r.stderr
        assert "build -f control-plane/Dockerfile" in calls and "stack deploy" in calls


def test_deploy_does_not_replace_a_registry_image_unasked(run):
    live = "acme/koyracloud:abc1234@sha256:00"
    r, calls = run("deploy.sh", live=live)
    assert r.returncode == 1 and "KOYRA_IMAGE=acme/koyracloud:abc1234 " in r.stderr
    assert "stack deploy" not in calls and "build" not in calls
    r, calls = run("deploy.sh", live=live, KOYRA_IMAGE="acme/koyracloud:abc1234")
    assert r.returncode == 0 and "stack deploy" in calls and "control-plane/Dockerfile" not in calls
    r, calls = run("deploy.sh", live=live, KOYRA_IMAGE="koyracloud:local")
    assert r.returncode == 0 and "control-plane/Dockerfile" in calls


def test_deploy_stops_when_the_image_would_land_on_another_node(run):
    r, calls = run("deploy.sh", KOYRA_CONTROL_NODE="node2")
    assert r.returncode == 1 and "node2" in r.stderr and "stack deploy" not in calls


def test_the_stack_passes_the_edge_settings_to_the_apps():
    env = yaml.safe_load((DEPLOY / "koyracloud-stack.yml").read_text())["services"]["control-plane"]["environment"]
    example = (DEPLOY / "koyracloud.env.example").read_text()
    for name in ("KOYRA_TRAEFIK_NETWORK", "KOYRA_CERT_RESOLVER", "KOYRA_HTTPS_ENTRYPOINT"):
        assert name in env and f"\n{name}=" in example
