"""GitHub OAuth login, allowlist, and signed-cookie sessions.

OAuth is done with plain httpx calls (no extra session middleware needed). The
allowlist and session encode/decode are pure and unit-tested. A dev-login bypass
(``KOYRA_DEV_LOGIN``) skips OAuth entirely for local work.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import secrets

import httpx
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer

SESSION_COOKIE = "koyra_session"
OAUTH_STATE_COOKIE = "koyra_oauth_state"
SESSION_MAX_AGE = 60 * 60 * 24 * 14  # 14 days
_SALT = "koyra-session"

GITHUB_AUTHORIZE = "https://github.com/login/oauth/authorize"
GITHUB_TOKEN = "https://github.com/login/oauth/access_token"
GITHUB_USER = "https://api.github.com/user"

# Service tokens: ``Authorization: Bearer koyra_...``. The prefix makes a
# leaked token easy to recognise and grep for; only its sha256 is stored.
API_TOKEN_PREFIX = "koyra_"
TOKEN_IDENTITY_PREFIX = "token:"

# What a token may call. An "admin" token acts as the admin who made it. Every
# other scope is an allow-list of (method, route template): a route that is not
# listed is refused, so a new route is closed to it until someone adds it here
# (tests/test_token_scopes.py fails until then). List a route by what it does,
# not by its method: GET .../analytics writes a row, GET .../logs holds a thread,
# GET .../env returns plain values.
ADMIN_SCOPE = "admin"
TOKEN_SCOPES: dict[str, frozenset[tuple[str, str]]] = {
    "read": frozenset({
        ("GET", "/api/me"),
        ("GET", "/api/apps"),
        ("GET", "/api/apps/status"),
        ("GET", "/api/apps/{app_id}"),
        ("GET", "/api/apps/{app_id}/status"),
        ("GET", "/api/apps/{app_id}/uptime"),
        ("GET", "/api/apps/{app_id}/background"),
        ("GET", "/api/apps/{app_id}/deploys"),
        ("GET", "/api/apps/{app_id}/runtime-logs"),
        ("GET", "/api/apps/{app_id}/workers/{worker}/logs"),
        ("GET", "/api/apps/{app_id}/cron/{job_id}/runs"),
        ("GET", "/api/apps/{app_id}/cron/{job_id}/runs/{run_id}/log"),
        ("GET", "/api/deploys/{deploy_id}"),
        ("GET", "/api/deploys/{deploy_id}/log"),
    }),
}


class TokenLogin(str):
    """The identity ``token:<name>`` with what the token may do, as checked when
    the request came in. Carrying it saves a database lookup at every check: one
    made while a route holds its own connection can use up the pool. The same
    text as a plain ``str`` has no rights."""
    scope: str
    app_ids: frozenset[int] | None   # None = every app
    expires_at: dt.datetime | None

    def __new__(cls, name: str, scope: str, app_ids: frozenset[int] | None,
                expires_at: dt.datetime | None) -> "TokenLogin":
        self = super().__new__(cls, TOKEN_IDENTITY_PREFIX + name)
        self.scope, self.app_ids, self.expires_at = scope, app_ids, expires_at
        return self


# Each call to these runs docker or returns a lot of text, so they have their own,
# lower limit for scoped tokens.
LOG_ROUTES = frozenset({
    "/api/apps/{app_id}/runtime-logs",
    "/api/apps/{app_id}/workers/{worker}/logs",
    "/api/apps/{app_id}/cron/{job_id}/runs/{run_id}/log",
    "/api/deploys/{deploy_id}/log",
})


def is_allowed(login: str, allowed_logins: list[str]) -> bool:
    """A login is allowed only if it appears in the allowlist (case-insensitive).
    An empty allowlist denies everyone (fail-closed)."""
    return login.lower() in {x.lower() for x in allowed_logins}


def _serializer(secret: str) -> URLSafeTimedSerializer:
    return URLSafeTimedSerializer(secret, salt=_SALT)


def make_session(login: str, secret: str) -> str:
    return _serializer(secret).dumps({"login": login})


def read_session(token: str, secret: str, max_age: int = SESSION_MAX_AGE) -> str | None:
    try:
        data = _serializer(secret).loads(token, max_age=max_age)
        return data.get("login")
    except (BadSignature, SignatureExpired):
        return None


def authorize_url(client_id: str, redirect_uri: str, state: str,
                  scope: str = "read:user") -> str:
    from urllib.parse import urlencode
    q = {"client_id": client_id, "redirect_uri": redirect_uri, "state": state}
    if scope:  # OAuth Apps need a scope; a GitHub App's permissions live on the app
        q["scope"] = scope
    return f"{GITHUB_AUTHORIZE}?{urlencode(q)}"


def _token_post(data: dict, client: httpx.Client) -> dict:
    tok = client.post(GITHUB_TOKEN, headers={"Accept": "application/json"},
                      data=data).json()
    if not tok.get("access_token"):
        raise ValueError(f"github token exchange failed: {tok}")
    return tok


def exchange_code(code: str, client_id: str, client_secret: str,
                  client: httpx.Client | None = None) -> tuple[str, dict]:
    """Exchange an OAuth code for (github login, token response). For a GitHub
    App with expiring user tokens the response also carries refresh_token and
    expires_in. ``client`` is injectable for tests."""
    owns = client is None
    client = client or httpx.Client(timeout=15)
    try:
        tok = _token_post({"client_id": client_id, "client_secret": client_secret,
                           "code": code}, client)
        user = client.get(
            GITHUB_USER,
            headers={"Authorization": f"Bearer {tok['access_token']}",
                     "Accept": "application/json"},
        ).json()
        login = user.get("login")
        if not login:
            raise ValueError(f"github user fetch failed: {user}")
        return login, tok
    finally:
        if owns:
            client.close()


def refresh_token(refresh: str, client_id: str, client_secret: str,
                  client: httpx.Client | None = None) -> dict:
    """Trade a GitHub App refresh token for a new access + refresh token pair."""
    owns = client is None
    client = client or httpx.Client(timeout=15)
    try:
        return _token_post({"client_id": client_id, "client_secret": client_secret,
                            "grant_type": "refresh_token", "refresh_token": refresh},
                           client)
    finally:
        if owns:
            client.close()


def new_api_token() -> str:
    return API_TOKEN_PREFIX + secrets.token_urlsafe(32)


def hash_api_token(token: str, scope: str = ADMIN_SCOPE) -> str:
    """What the database stores. A scoped token is hashed with its scope and with
    another function, so no string a caller can send has an admin hash equal to
    it. A changed ``scope`` column therefore cannot promote a token, and a
    release from before scopes (which made every token an admin) does not know
    it after a rollback."""
    if scope == ADMIN_SCOPE:
        return hashlib.sha256(token.encode()).hexdigest()
    return hashlib.sha512(f"{scope}:{token}".encode()).hexdigest()[:64]


def bearer_token(authorization: str | None) -> str | None:
    """The token from an ``Authorization: Bearer <token>`` header, else None.
    Header only: a token in the query string would land in access logs."""
    if not authorization:
        return None
    scheme, _, value = authorization.partition(" ")
    if scheme.lower() != "bearer":
        return None
    return value.strip() or None
