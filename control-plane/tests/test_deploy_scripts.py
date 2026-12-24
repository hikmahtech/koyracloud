"""deploy/*.sh with a fake docker that only records its calls (#102)."""
import os
import subprocess
from pathlib import Path

import pytest
import yaml

DEPLOY = Path(__file__).resolve().parents[2] / "deploy"
FAKE = r"""#!/bin/sh
case "$*" in *"stack deploy"*) echo "stack deploy image=$KOYRA_IMAGE" >> "$CALLS" ;; esac
echo "$*" >> "$CALLS"
case "$*" in
  *"Placement.Constraints"*) printf 'node.role == manager\nnode.hostname == node1\n' ;;
  *"service inspect"*) case "$LIVE" in
    "") echo "Error: no such service: koyracloud_control-plane" >&2; exit 1 ;;
    ERROR) echo "ssh: connection reset" >&2; exit 1 ;;
    *) echo "WARNING: old client" >&2; echo "$LIVE" ;; esac ;;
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

    def _run(script, *args, live="", **env):
        calls.write_text("")
        r = subprocess.run(["bash", str(DEPLOY / script), *args], capture_output=True, text=True, timeout=60, env={
            "PATH": f"{tmp_path}:{os.environ['PATH']}", "CALLS": str(calls), "LIVE": live,
            "KOYRA_ENV_FILE": "/nonexistent", "KOYRA_CONTROL_NODE": "node1", "KOYRA_HOST": "h.test", **env})
        return r, calls.read_text()
    return _run


def test_deploy_builds_on_a_fresh_install_or_over_its_own_image(run):
    for live in ("", "koyracloud:local"):
        r, calls = run("deploy.sh", live=live)
        assert r.returncode == 0, r.stderr
        assert "build -f control-plane/Dockerfile" in calls and "stack deploy" in calls


RELEASE = "acme/koyracloud:abc1234@sha256:00"


@pytest.mark.parametrize("env", [{}, {"KOYRA_IMAGE": "acme/koyracloud:old"}, {"KOYRA_IMAGE": "acme/koyracloud:abc1234"}])
def test_deploy_does_not_replace_a_release_unasked(run, env):
    for live in (RELEASE, RELEASE.split("@")[0]):
        r, calls = run("deploy.sh", live=live, DOCKER_CONTEXT="prod", **env)
        assert r.returncode == 1 and r.stderr.count("DOCKER_CONTEXT=prod ") == 2
        assert "stack deploy" not in calls and "build" not in calls


def test_settings_only_keeps_the_exact_image_and_builds_nothing(run):
    r, calls = run("deploy.sh", "--settings-only", live=RELEASE)
    assert r.returncode == 0, r.stderr
    assert f"stack deploy image={RELEASE}" in calls and "build" not in calls and "push" not in calls
    assert run("deploy.sh", "--settings-only")[0].returncode == 1       # nothing live to keep


@pytest.mark.parametrize("node", ["other", "node", "node11"])
def test_settings_only_does_not_move_the_control_plane(run, node):
    r, calls = run("deploy.sh", "--settings-only", live=RELEASE, KOYRA_CONTROL_NODE=node)
    assert r.returncode == 1 and "Move its data first" in r.stderr and "stack deploy" not in calls


def test_build_replaces_a_release_when_asked(run):
    r, calls = run("deploy.sh", "--build", live=RELEASE)
    assert r.returncode == 0 and "stack deploy image=koyracloud:local" in calls


def test_an_unknown_answer_is_not_a_fresh_install(run):
    r, calls = run("deploy.sh", live="ERROR")
    assert r.returncode == 1 and "cannot see what is live" in r.stderr and "build" not in calls


def test_deploy_stops_when_the_image_would_land_on_another_node(run):
    r, calls = run("deploy.sh", KOYRA_CONTROL_NODE="node2")
    assert r.returncode == 1 and "node2" in r.stderr and "stack deploy" not in calls


def test_the_stack_passes_the_edge_settings_to_the_apps():
    env = yaml.safe_load((DEPLOY / "koyracloud-stack.yml").read_text())["services"]["control-plane"]["environment"]
    example = (DEPLOY / "koyracloud.env.example").read_text()
    for name in ("KOYRA_TRAEFIK_NETWORK", "KOYRA_CERT_RESOLVER", "KOYRA_HTTPS_ENTRYPOINT"):
        assert name in env and f"\n{name}=" in example
