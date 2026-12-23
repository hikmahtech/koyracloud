"""Shared-Redis provisioning: one koyracloud-owned Redis instance, isolated per
app with an ACL user scoped to a ``<app>:*`` key + channel prefix.

The pure helpers (``acl_setuser_args``, ``redis_url``) are unit-tested. A
``RedisAdmin`` Protocol lets tests inject a fake instead of a live Redis, the
same way ``DockerControl`` is faked.
"""
from __future__ import annotations

import secrets
import threading
import time
from typing import Protocol

from koyracloud.config import Settings
from koyracloud.crypto import CryptoBox
from koyracloud.db import Database
from koyracloud.models import AppRedis


def acl_setuser_args(username: str, password: str, prefix: str) -> list[str]:
    """Args after ``ACL SETUSER <username>`` that create/replace a per-app user:
    enabled, this password only, access limited to keys and pub/sub channels
    under ``<prefix>:``, all commands EXCEPT the dangerous/admin ones (so an app
    can't FLUSHALL the shared instance or read another app's keyspace)."""
    return [
        "reset",                 # start from a clean, no-access user
        "on",
        f">{password}",
        f"~{prefix}:*",          # keys under <prefix>:
        f"&{prefix}:*",          # pub/sub channels under <prefix>:
        "+@all",
        "-@dangerous",
        "-@admin",
    ]


def redis_url(username: str, password: str, host: str, port: int, db: int = 0) -> str:
    return f"redis://{username}:{password}@{host}:{port}/{db}"


# Held across "read the credential row, then change the ACL user", so restoring a
# user can't race an app's delete (and bring its login back) or its first deploy.
_acl_lock = threading.Lock()


class RedisAdmin(Protocol):
    def set_user(self, username: str, password: str, prefix: str) -> None:
        """Create/replace the scoped ACL user. Raises on failure."""

    def delete_user(self, username: str) -> None:
        """Drop the ACL user (best-effort teardown)."""

    def list_users(self) -> list[str]:
        """Names of every ACL user on the instance. Raises on failure."""


class RedisClientAdmin:
    """Live implementation against the shared Redis, authenticated as the admin
    (``default``) user. The client is created lazily so importing this module
    never opens a connection (tests + unconfigured instances stay inert)."""

    def __init__(self, host: str, port: int, admin_password: str):
        self._host, self._port, self._admin = host, port, admin_password
        self._client = None

    def _conn(self):
        if self._client is None:
            import redis  # local import: only needed when actually provisioning
            self._client = redis.Redis(
                host=self._host, port=self._port, username="default",
                password=self._admin, socket_timeout=5, decode_responses=True)
        return self._client

    def set_user(self, username: str, password: str, prefix: str) -> None:
        self._conn().execute_command(
            "ACL", "SETUSER", username, *acl_setuser_args(username, password, prefix))

    def delete_user(self, username: str) -> None:
        self._conn().execute_command("ACL", "DELUSER", username)

    def list_users(self) -> list[str]:
        return list(self._conn().execute_command("ACL", "USERS"))


def missing_users(db: Database, admin: RedisAdmin) -> list[str]:
    """Username of every app credential Redis has no ACL user for."""
    present = set(admin.list_users())
    with db.session() as s:
        return [u for (u,) in s.query(AppRedis.username) if u not in present]


def drop_user(admin: RedisAdmin, username: str) -> None:
    """Delete an app's ACL user. Call it after the credential row is gone."""
    with _acl_lock:
        admin.delete_user(username)


def restore_missing_users(db: Database, crypto: CryptoBox, admin: RedisAdmin) -> list[str]:
    """Re-create the ACL users a Redis restart wiped (they live in its memory
    only) and return their names. The stored password is reused, so running
    containers recover on their next connect, with no redeploy."""
    restored = []
    for username in missing_users(db, admin):
        try:
            with _acl_lock:
                with db.session() as s:   # re-read: the app may be gone by now
                    row = s.query(AppRedis).filter_by(username=username).first()
                    if row is None:
                        continue
                    password = crypto.decrypt(row.password_encrypted)
                # The prefix comes from the stored username, which is what the
                # running containers hold, even if the app was renamed since.
                admin.set_user(username, password, username.removeprefix("app-"))
            restored.append(username)
        except Exception as e:  # noqa: BLE001 — one bad row must not block the rest
            print(f"[koyra:redis] could not restore ACL user {username}: "
                  f"{type(e).__name__}", flush=True)
    return restored


class AclReconciler:
    """Loop, not a one-shot at boot: Redis can restart at any time, including
    just after the control plane."""

    def __init__(self, db: Database, crypto: CryptoBox, admin: RedisAdmin,
                 interval_seconds: int = 60):
        self.db, self.crypto, self.admin = db, crypto, admin
        self.interval = interval_seconds
        self._last_error = ""

    def tick(self) -> None:
        try:
            for username in restore_missing_users(self.db, self.crypto, self.admin):
                print(f"[koyra:redis] restored ACL user {username}", flush=True)
            self._last_error = ""
        except Exception as e:  # noqa: BLE001 — never let the loop die
            error = type(e).__name__
            if error != self._last_error:   # log an outage once, not every minute
                print(f"[koyra:redis] ACL check failed: {error}", flush=True)
            self._last_error = error

    def _run(self) -> None:
        while True:
            self.tick()
            time.sleep(self.interval)

    def start(self) -> None:
        threading.Thread(target=self._run, daemon=True).start()


def provision(db: Database, crypto: CryptoBox, settings: Settings,
              admin: RedisAdmin, app_id: int, app_name: str) -> str:
    """Ensure the app's scoped ACL user exists and return its stable REDIS_URL.

    The password is generated once and stored encrypted, so the URL is identical
    across redeploys. Raises if the instance has no admin password configured —
    the app asked for a bus the instance can't provide."""
    if not settings.redis_admin_password:
        raise RuntimeError(
            "manifest sets `redis: true` but this koyracloud instance has no "
            "Redis configured (KOYRA_REDIS_ADMIN_PASSWORD is unset)")
    username = f"app-{app_name}"
    with _acl_lock:
        with db.session() as s:
            row = s.get(AppRedis, app_id)
            if row is None:
                password = secrets.token_urlsafe(24)
                row = AppRedis(app_id=app_id, username=username,
                               password_encrypted=crypto.encrypt(password))
                s.add(row)
                s.commit()
            else:
                password = crypto.decrypt(row.password_encrypted)
                if row.username != username:   # app renamed: keep the URL in sync
                    row.username = username
                    s.commit()
        # The key/channel prefix is the app name (the contract surfaced to authors).
        admin.set_user(username, password, app_name)
    return redis_url(username, password, settings.redis_host, settings.redis_port)
