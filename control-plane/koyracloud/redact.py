"""Replace values the platform knows (env vars, secrets, its own credentials) in
text it shows. It matches exact values, so it cannot catch a secret the platform
never stored, one that has since been changed, or one under ``MIN_LENGTH``."""
from __future__ import annotations

import base64
import json
import logging
import re
from typing import Callable, Iterable
from urllib.parse import parse_qsl, quote, quote_plus, unquote

from cryptography.fernet import InvalidToken

from koyracloud.models import App, AppRedis

MIN_LENGTH = 8   # shorter values ("8000", "true") would blank out ordinary text

# Every Settings field read through config._secret (a test keeps this complete).
PLATFORM_SECRETS = (
    "secret_key", "session_secret", "redis_admin_password", "github_client_secret",
    "github_pat", "webhook_secret", "resend_api_key", "cloudflare_api_token")

# The login part of any URL: "://user:password@".
_URL_LOGIN = re.compile(r"""://[^/\s"'<>]*@""")
# Two readings: up to the next "/" (a list of URLs), or up to the last "@" (a
# password with a raw "/" in it).
_URL_PASSWORDS = (re.compile(r"://[^/\s:@]*:([^/\s]+)@"), re.compile(r"://[^/\s:@]*:(\S+)@"))


def _parts(value: str) -> set[str]:
    """The value, each of its lines (a log prefixes every line, so a multi-line
    key never appears whole), and the password inside a connection URL."""
    out = {value, value.strip(), *(line.strip() for line in value.splitlines())}
    for pattern in _URL_PASSWORDS:
        for password in pattern.findall(value):
            out |= {password, unquote(password)}
    return {v for v in out if len(v.strip()) >= MIN_LENGTH}


def _forms(value: str) -> set[str]:
    """How a value may be written: plain, inside JSON, URL-encoded, base64. Each
    language has its own spelling of the first two encodings."""
    raw = value.encode()
    urls = {quote(value), quote(value, safe=""), quote_plus(value),
            quote(value, safe="!'()*")}                       # JavaScript
    urls |= {re.sub("%..", lambda m: m[0].lower(), u) for u in urls}
    texts = {json.dumps(value, ensure_ascii=a)[1:-1] for a in (True, False)}
    texts |= {t.replace("/", "\\/") for t in texts}           # PHP
    texts |= {t.replace("&", "\\u0026").replace("<", "\\u003c").replace(">", "\\u003e")
              for t in texts}                                 # Go
    return {value, *urls, *texts, base64.b64encode(raw).decode().rstrip("="),
            base64.urlsafe_b64encode(raw).decode().rstrip("=")}


def repo_secrets(url: str) -> list[str]:
    """What a repo URL can hide: the login in ``https://user:token@host/...``,
    whole and each part (either can be the token), and the query with its values."""
    if not url.startswith("https://"):
        return []
    rest, _, query = url[len("https://"):].partition("?")
    out = [query, *(v for _, v in parse_qsl(query))] if query else []
    login = (rest if "@" in rest else url[len("https://"):]).rpartition("@")[0]
    return [login, *login.split(":", 1), *out] if login else out


def redactor(pairs: Iterable[tuple[str, str]], names: bool = True) -> Callable[[str], str]:
    """A function that replaces every known form of every (name, value) with
    ``[redacted:name]`` (``[redacted]`` without ``names``), longest first so a value inside another one does not
    leave the rest of it behind."""
    known: dict[str, str] = {}
    for name, value in pairs:
        for part in _parts(value):
            for form in _forms(part):
                known.setdefault(form, f"[redacted:{name}]" if names else "[redacted]")
    ordered = sorted(known, key=len, reverse=True)

    def redact(text: str) -> str:
        for form in ordered:
            text = text.replace(form, known[form])
        return text
    return redact


def for_app(s, app: App, crypto, settings, *, env: bool = True, names: bool = True,
            url_logins: bool = True) -> Callable[[str], str]:
    """A redactor for text about ``app``: its secrets, Redis password and repo
    login and the platform's own credentials; with ``env`` its plain env values
    too, and with ``url_logins`` the login in any URL, known or not."""
    pairs = [(e.key, e.value) for e in app.env_vars] if env else []
    encrypted = [(x.key, x.value_encrypted) for x in app.secrets]
    if ar := s.get(AppRedis, app.id):
        encrypted.append(("REDIS_URL", ar.password_encrypted))
    for key, value in encrypted:
        try:
            pairs.append((key, crypto.decrypt(value)))
        except InvalidToken:   # stored under another key: nothing to look for
            logging.warning("cannot redact %s of app %s: it does not decrypt", key, app.name)
    pairs += [("REPO_LOGIN", v) for v in repo_secrets(app.repo_url)]
    pairs += [(f.upper(), getattr(settings, f)) for f in PLATFORM_SECRETS]
    known = redactor(pairs, names)
    return lambda text: _URL_LOGIN.sub("://", known(text)) if url_logins else known(text)
