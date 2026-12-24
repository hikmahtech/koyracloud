"""Docker Swarm control. The real implementation shells out to the docker CLI
(using the mounted socket in production). A Protocol lets tests inject a fake.
"""
from __future__ import annotations

import os
import re
import subprocess
import tempfile
import time
from typing import Iterator, Protocol

import yaml


def _text(v: str | bytes | None) -> str:
    """TimeoutExpired carries whatever was read; it may be bytes or None."""
    if v is None:
        return ""
    return v if isinstance(v, str) else v.decode(errors="replace")


class DockerUnavailable(RuntimeError):
    """Docker did not answer, so the state is unknown. Not the same as "nothing
    runs", which is what an empty answer means (#91)."""


class DockerTimeout(DockerUnavailable):
    """Docker is there, but too slow."""


LOG_CUT_NOTICE = "[koyra] log cut: only the newest part is shown\n"


def newest_part(log: str, chars: int) -> str:
    """The end of a log, with a notice when it was cut. The rest of the
    line it was cut in goes too: it can be the second half of a secret, which
    masking would not recognise. On one long line, only the rest of the word goes."""
    if len(log) <= chars:
        return log
    tail = log[-chars:]
    if log[-chars - 1] == "\n":
        return LOG_CUT_NOTICE + tail
    rest = tail.partition("\n")[2]
    return LOG_CUT_NOTICE + (rest if rest.strip() else (tail.split(None, 1)[1:] or [""])[0])


class DockerControl(Protocol):
    def image_build(self, tag: str, context_dir: str,
                    build_args: dict | None = None,
                    dockerfile: str | None = None,
                    flags: tuple[str, ...] = ()) -> Iterator[str]:
        """`docker build` a per-app image from a local context; yields output.
        Raises on non-zero exit."""

    def image_id(self, image: str) -> tuple[str, str]:
        """(id, problem) of an image, after a try to pull its newest version."""

    def image_tag(self, src: str, dst: str) -> None:
        """`docker tag` — add a second tag (e.g. :latest) to a built image."""

    def image_push(self, tag: str) -> Iterator[str]:
        """`docker push` an image to the registry; yields output."""

    def deploy(self, stack: str, stack_dict: dict) -> Iterator[str]:
        """Deploy/update a stack; yields output lines. Raises on failure."""

    def remove(self, stack: str) -> Iterator[str]:
        """Remove a stack; yields output lines."""

    def service_logs(self, service: str, tail: int = 200) -> str:
        """Recent runtime logs of a running service."""

    def service_status(self, service: str) -> dict:
        """Live swarm status: running/desired replicas, per-task state, the
        service's update state ('' / updating / completed / paused /
        rollback_*), and recent task error strings (untruncated, including
        tasks swarm already gave up on)."""

    def ping(self) -> None:
        """Raises ``DockerUnavailable`` when docker cannot be used: no CLI, no
        socket, no permission. A daemon that is only slow is no error."""

    def services_overview(self) -> dict:
        """One-shot {service_name: {running, desired}} for all services."""

    def run_job(self, name: str, image: str, command: str,
                env: dict | None = None, networks: list[str] | None = None,
                timeout: int = 600) -> tuple[int, str]:
        """Run a one-shot job container to completion; return (exit_code,
        combined output). Raises ``TimeoutError`` past ``timeout``."""

    def remove_job(self, name: str) -> None:
        """Stop and remove a job container; fine if it is already gone. Raises
        when it could not be removed."""


class CLIDockerControl:
    def __init__(self, docker_bin: str = "docker", context: str | None = None,
                 resolve_image_never: bool = False):
        ctx = ["--context", context] if context else []
        self._base = [docker_bin, *ctx]
        self._resolve_image_never = resolve_image_never
        self._overview_cache: dict | None = None
        self._overview_ts = 0.0

    def _stream(self, args: list[str]) -> Iterator[str]:
        proc = subprocess.Popen(
            [*self._base, *args],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1)
        assert proc.stdout is not None
        for line in proc.stdout:
            yield line.rstrip("\n")
        if proc.wait() != 0:
            # Never the full command: a build's --build-arg flags hold env values,
            # and this text reaches the deploy log, the email and the webhook.
            raise RuntimeError(f"`docker {args[0]}` exited {proc.returncode}")

    def image_build(self, tag: str, context_dir: str,
                    build_args: dict | None = None,
                    dockerfile: str | None = None,
                    flags: tuple[str, ...] = ()) -> Iterator[str]:
        args = ["build", "-t", tag, *flags]
        if dockerfile:
            args += ["-f", dockerfile]
        for k, v in (build_args or {}).items():
            args += ["--build-arg", f"{k}={v}"]
        args.append(context_dir)
        yield f"building image {tag}"
        yield from self._stream(args)

    def image_id(self, image: str) -> tuple[str, str]:
        problem = ""
        try:
            r = subprocess.run([*self._base, "pull", "-q", image],
                               capture_output=True, text=True, timeout=600)
            if r.returncode != 0:
                problem = (r.stderr or "").strip()[-300:] or f"exit {r.returncode}"
            r = subprocess.run([*self._base, "image", "inspect", image, "--format", "{{.Id}}"],
                               capture_output=True, text=True, timeout=30)
        except (subprocess.TimeoutExpired, OSError) as e:
            return "", type(e).__name__
        return (r.stdout.strip() if r.returncode == 0 else ""), problem

    def remove_job(self, name: str) -> None:
        r = subprocess.run([*self._base, "rm", "-f", name],
                           capture_output=True, text=True, timeout=30)
        if r.returncode != 0 and "no such container" not in r.stderr.lower():
            raise RuntimeError(f"could not remove job container {name}: {r.stderr.strip()}")

    def image_tag(self, src: str, dst: str) -> None:
        subprocess.run([*self._base, "tag", src, dst], check=True)

    def image_push(self, tag: str) -> Iterator[str]:
        yield f"pushing {tag}"
        yield from self._stream(["push", tag])

    def deploy(self, stack: str, stack_dict: dict) -> Iterator[str]:
        # `docker stack deploy` interpolates ${...}/$VAR in the compose file, so a
        # literal $ in any env value must be escaped to $$ or the deploy errors
        # ("invalid interpolation format"). Env/secret values are the only
        # user-controlled free text in the rendered stack; escape them in place.
        for svc in stack_dict.get("services", {}).values():
            env = svc.get("environment")
            if isinstance(env, dict):
                svc["environment"] = {
                    k: (v.replace("$", "$$") if isinstance(v, str) else v)
                    for k, v in env.items()
                }
        with tempfile.NamedTemporaryFile("w", suffix=".yml", delete=False) as f:
            yaml.safe_dump(stack_dict, f, sort_keys=False)
            path = f.name
        try:
            yield f"deploying stack {stack}"
            args = ["stack", "deploy", "-c", path, "--with-registry-auth", "--prune"]
            if self._resolve_image_never:
                args.append("--resolve-image=never")
            yield from self._stream([*args, stack])
        finally:
            os.unlink(path)

    def remove(self, stack: str) -> Iterator[str]:
        yield from self._stream(["stack", "rm", stack])

    def service_logs(self, service: str, tail: int = 200) -> str:
        cmd = [*self._base, "service", "logs", "--no-task-ids", "--timestamps",
               "--tail", str(tail), service]
        try:
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
            out, err, failed = r.stdout, r.stderr, r.returncode != 0
        except subprocess.TimeoutExpired as e:
            # Non-follow `docker service logs` still sometimes never closes the
            # stream when the service has shut-down tasks, so the call hangs
            # forever and the endpoint 500s. Everything read before the deadline
            # is good, so keep it rather than losing the whole response.
            out, err, failed = _text(e.stdout), _text(e.stderr), False
        if failed:
            return (err or "").strip() or "(no logs yet — service not running)"
        # `docker service logs` merges every task of the service — including
        # shut-down ones from earlier deploys — without sorting across them, and
        # applies --tail per task. So the newest lines land mid-buffer and the
        # last line can be an hour-old dead task. Every line carries its own
        # RFC3339Nano prefix, so sort on that and keep the newest `tail` lines.
        lines = (out + err).splitlines()
        lines.sort(key=lambda ln: ln.split(" ", 1)[0])
        return "\n".join(lines[-tail:])

    def _ask(self, *args: str) -> str | None:
        """The output of a read-only command. None if the service it asks about
        does not exist; any other failure raises ``DockerUnavailable``."""
        try:
            r = subprocess.run([*self._base, *args], capture_output=True, text=True, timeout=15)
        except subprocess.TimeoutExpired:
            raise DockerTimeout("docker did not answer in 15 s") from None
        except OSError as e:
            raise DockerUnavailable(f"docker did not answer ({type(e).__name__})") from None
        if r.returncode == 0:
            return r.stdout or ""
        err = (r.stderr or "").strip()
        if re.search(r"no such service|service \S+ not found", err, re.I):
            return None
        raise DockerUnavailable(f"docker did not answer: {err[-300:] or f'exit {r.returncode}'}")

    def ping(self) -> None:
        try:
            self._ask("version", "--format", "{{.Server.Version}}")
        except DockerTimeout:
            pass

    def service_status(self, service: str) -> dict:
        gone = {"exists": False, "running": 0, "desired": 0, "tasks": [],
                "update_state": "", "errors": []}
        desired = self._ask("service", "inspect", service, "--format",
                            "{{.Spec.Mode.Replicated.Replicas}}"
                            "||{{if .UpdateStatus}}{{.UpdateStatus.State}}{{end}}")
        if desired is None:
            return gone
        desired_s, _, update_state = desired.strip().partition("||")
        try:
            desired_n = int(desired_s or 0)
        except ValueError:
            desired_n = 0
        ps = self._ask("service", "ps", service, "--no-trunc", "--format",
                       "{{.CurrentState}}||{{.DesiredState}}||{{.Error}}||{{.Node}}||{{.Image}}")
        if ps is None:      # removed since
            return gone
        tasks, running, errors = [], 0, []
        for line in ps.splitlines():
            parts = (line.split("||") + ["", "", "", "", ""])[:5]
            cur, des, err, node, img = parts
            # Task errors are collected from EVERY task, history included — a
            # Rejected/Failed task leaves the desired-Running set almost
            # immediately, and its error string is exactly what makes a
            # non-converging deploy debuggable.
            if err and err not in errors:
                errors.append(err)
            if des == "Running":  # current desired-state tasks only (skip history)
                tasks.append({"state": cur, "desired": des, "error": err,
                              "node": node, "image": img})
                if cur.startswith("Running"):
                    running += 1
        # Every current task, not a sample: the deploy wait counts this list's
        # new-image tasks against `desired`, so a cap below the replica count
        # could never converge (issue #104). It holds desired-Running tasks
        # only, so its length follows the replica count.
        return {"exists": True, "running": running, "desired": desired_n,
                "tasks": tasks, "update_state": update_state,
                "errors": errors[:3]}

    def services_overview(self) -> dict:
        # ponytail: 5s TTL cache. The dashboard polls this for every app's
        # replica dots; during a deploy `service ls` crawls toward its timeout
        # and, on the single uvicorn worker, can starve other requests. Stale-by-
        # 5s is fine for status dots. Single worker => no lock needed.
        now = time.monotonic()
        if self._overview_cache is not None and now - self._overview_ts < 5:
            return self._overview_cache
        # Raises when docker does not answer, so that is never cached.
        listed = self._ask("service", "ls", "--format", "{{.Name}}\t{{.Replicas}}") or ""
        out: dict = {}
        for line in listed.splitlines():
            if "\t" not in line:
                continue
            name, rep = line.split("\t", 1)
            token = rep.strip().split(" ")[0]  # "1/1" (ignore "(max N per node)")
            try:
                run_s, des_s = token.split("/")
                out[name] = {"running": int(run_s), "desired": int(des_s)}
            except ValueError:
                continue
        self._overview_cache = out
        self._overview_ts = now
        return out

    def run_job(self, name: str, image: str, command: str,
                env: dict | None = None, networks: list[str] | None = None,
                timeout: int = 600) -> tuple[int, str]:
        # Jobs used to be `service create --mode replicated-job` + poll +
        # `service logs` + `service rm`, but swarm re-runs completed job tasks
        # under multi-manager reconciliation (observed live: one tick executed
        # 8×) and the timeout path lost the container's output entirely. A
        # plain `docker run --rm` on the control node is one synchronous call
        # with the exit code and logs for free; the shared overlay network is
        # attachable, so the job still reaches redis and friends.
        args = ["run", "--rm", "--name", name]
        for k, v in (env or {}).items():
            args += ["--env", f"{k}={v}"]
        for net in (networks or []):
            args += ["--network", net]
        # command runs as `sh -c "<command>"` inside the image; passed as argv
        # (no host shell), so the only shell is the container's.
        args += [image, "sh", "-c", command]
        try:
            # One stream: errors stay in order, and a timeout keeps them too (#86).
            r = subprocess.run([*self._base, *args], stdout=subprocess.PIPE,
                               stderr=subprocess.STDOUT, text=True, timeout=timeout)
        except subprocess.TimeoutExpired as exc:
            subprocess.run([*self._base, "rm", "-f", name],
                           capture_output=True, text=True, timeout=30)
            out = exc.stdout or ""
            if isinstance(out, bytes):
                out = out.decode(errors="replace")
            raise TimeoutError(
                f"cron job {name} did not finish within {timeout}s; "
                f"output so far:\n{newest_part(out, 4000)}") from exc
        return r.returncode, r.stdout or ""
