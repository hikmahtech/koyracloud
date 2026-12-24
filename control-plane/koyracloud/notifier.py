"""Email notifications via Resend. Inert (no-op) until RESEND_API_KEY is set, so
it's safe to wire everywhere and switch on later."""
from __future__ import annotations

import html
import logging
import threading
import time
import uuid
from dataclasses import dataclass

import httpx

from koyracloud.config import Settings

RESEND_ENDPOINT = "https://api.resend.com/emails"


def _wrap(title: str, body_html: str) -> str:
    return (
        '<div style="font-family:system-ui,sans-serif;background:#0a0b0d;color:#e9ecf1;'
        'padding:28px;border-radius:12px;max-width:520px">'
        '<div style="font-weight:700;font-size:18px;color:#c8f04e">koyracloud</div>'
        f'<h2 style="font-size:20px;margin:14px 0 8px">{title}</h2>'
        f'<div style="color:#8a909c;line-height:1.6">{body_html}</div>'
        '</div>'
    )


# event -> (subject template, title, body) builders. Pure, unit-tested.
def render_event(event: str, app_name: str, detail: str = "", host: str = "") -> tuple[str, str]:
    # Escape every dynamic value before embedding it in HTML. The subject is
    # plain text; app_name there is fine unescaped.
    name_e = html.escape(app_name)
    host_e = html.escape(host, quote=True)
    detail_e = html.escape(detail[:300])
    link = (f'<a href="https://{host_e}" style="color:#c8f04e">{host_e}</a>'
            if host else name_e)
    table = {
        "deploy_live": (f"✅ {app_name} deployed",
                        _wrap("Deploy succeeded", f"{name_e} is live at {link}.")),
        "deploy_failed": (f"❌ {app_name} deploy failed",
                          _wrap("Deploy failed", f"{name_e} failed to deploy.<br><br>"
                                f"<code>{detail_e}</code>")),
        "deploy_rolled_back": (f"↩️ {app_name} rolled back",
                               _wrap("Rolled back", f"{name_e} was rolled back to a previous commit.")),
        "down": (f"🔴 {app_name} is down",
                 _wrap("Down alert", f"{name_e} ({link}) stopped responding.")),
        "cron_failed": (f"❌ {app_name} cron job failed",
                        _wrap("Cron job failed", f"{name_e}: <code>{detail_e}</code><br><br>"
                              "You get the next email when it works again.")),
        "cron_recovered": (f"🟢 {app_name} cron job works again",
                           _wrap("Cron job works again", f"{name_e}: <code>{detail_e}</code>")),
        "recovered": (f"🟢 {app_name} recovered",
                      _wrap("Recovered", f"{name_e} ({link}) is responding again.")),
    }
    return table.get(event, (f"{app_name}: {event}", _wrap(html.escape(event), name_e)))


@dataclass(frozen=True)
class Alert:
    app_id: int
    topic: str
    order: int   # a later alert has a higher number


class AlertStats:
    """Alerts that did not arrive, since the control plane started. An alert that
    fails unseen looks the same as nothing being wrong (#97)."""

    def __init__(self):
        self._lock = threading.Lock()
        self.failed = {"email": 0, "webhook": 0}
        self._last = 0
        self._newest: dict[tuple[int, str], Alert] = {}
        self._result: dict[int, tuple[int, str]] = {}   # app id -> (order, error)

    def begin(self, app_id: int, topic: str) -> Alert:
        with self._lock:
            self._last += 1
            alert = self._newest[app_id, topic] = Alert(app_id, topic, self._last)
            return alert

    def is_newest(self, alert: Alert) -> bool:
        return self._newest.get((alert.app_id, alert.topic)) is alert

    def record(self, channel: str, error: str, alert: Alert | None = None) -> None:
        with self._lock:
            if error:
                self.failed[channel] += 1
            # Retries end out of order: an older alert must not hide a newer result.
            if alert and alert.order > self._result.get(alert.app_id, (0, ""))[0]:
                self._result[alert.app_id] = (alert.order, error)

    def email_error(self, app_id: int) -> str:
        """Why this app's newest email failed; "" if it was sent. Kept per app: one
        person's bad address says nothing about another person's alerts."""
        return self._result.get(app_id, (0, ""))[1]


def _attempt(settings: Settings, payload: dict, client: httpx.Client, key: str) -> tuple[str, bool]:
    """One try. Returns (why it failed or "", whether a retry could help)."""
    try:
        r = client.post(RESEND_ENDPOINT,
                        headers={"Authorization": f"Bearer {settings.resend_api_key}",
                                 # The same on every try: a timeout does not say
                                 # whether Resend took the email.
                                 "Idempotency-Key": key},
                        json=payload)
    except Exception as e:  # noqa: BLE001 - never let a notification failure break a deploy
        logging.warning("email not sent: %s", type(e).__name__)
        return f"could not reach Resend ({type(e).__name__})", True
    if r.status_code < 300:
        return "", False
    logging.warning("email not sent: Resend answered %s: %s", r.status_code, r.text[:300])
    return f"Resend answered {r.status_code}", (
        r.status_code in (409, 429) or r.status_code >= 500)   # 409: the last try still runs


def send_email(settings: Settings, to: str, subject: str, html: str,
               client: httpx.Client | None = None, stats: AlertStats | None = None,
               retry_after: tuple[float, ...] = (), alert: Alert | None = None) -> bool:
    """Send via Resend. Returns False (no-op) if not configured or no recipient.
    ``retry_after`` holds the seconds to wait before each further try; use it off
    the request thread only. A retry is dropped once a newer alert replaces
    ``alert``: "down" must not arrive after "recovered"."""
    if not settings.resend_api_key or not to:
        return False
    owns = client is None
    client = client or httpx.Client(timeout=15)
    payload = {"from": settings.email_from, "to": [to], "subject": subject, "html": html}
    key = str(uuid.uuid4())
    try:
        for wait in (*retry_after, None):
            error, again = _attempt(settings, payload, client, key)
            if not error or not again or wait is None:
                break
            time.sleep(wait)
            if stats and alert and not stats.is_newest(alert):
                break
    finally:
        if owns:
            client.close()
    if stats is not None:
        stats.record("email", error, alert)
    return not error


# A "down" alert fires once, on the change, so a lost one never comes back.
RETRY_AFTER = (10, 60, 300)


def notify(settings: Settings, to: str, event: str, app_name: str,
           detail: str = "", host: str = "", client: httpx.Client | None = None,
           stats: AlertStats | None = None, alert: Alert | None = None) -> bool:
    subject, html = render_event(event, app_name, detail, host)
    return send_email(settings, to, subject, html, client=client, stats=stats,
                      retry_after=RETRY_AFTER, alert=alert)
