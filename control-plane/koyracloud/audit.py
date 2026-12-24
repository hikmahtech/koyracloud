"""One log line per API-token call, and a hook to store the ones worth keeping."""
from __future__ import annotations

import json
import logging
import time
from typing import Callable

from starlette.concurrency import run_in_threadpool

# Its own handler: the root logger shows WARNING and above only.
log = logging.getLogger("koyracloud.audit")
log.setLevel(logging.INFO)
log.propagate = False
if not log.handlers:
    log.addHandler(logging.StreamHandler())


class TokenAudit:
    """Plain ASGI, not ``@app.middleware``, which would sit in the way of the
    streaming deploy log. ``current_login`` puts ``token_name`` (and
    ``token_reason`` when it refuses) on ``request.state``; a request without a
    token passes through untouched."""

    def __init__(self, app, store: Callable[[dict], None]):
        self.app, self.store = app, store

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        status, start = 500, time.monotonic()   # 500: it raised before answering

        async def _send(message) -> None:
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
            await send(message)
        try:
            await self.app(scope, receive, _send)
        finally:
            state = scope.get("state") or {}
            if name := state.get("token_name"):
                call = {
                    "token": name, "method": scope["method"],
                    # The template, never the URL: a query string can hold anything.
                    "route": getattr(scope.get("route"), "path", ""),
                    "status": status,
                    "ids": {k: v for k, v in scope.get("path_params", {}).items()
                            if str(v).isascii() and str(v).isdigit()},
                    "ms": round((time.monotonic() - start) * 1000),
                    "ip": state.get("token_ip", ""), "reason": state.get("token_reason", ""),
                }
                log.info("api-token %s", json.dumps(call))   # JSON: no value can fake a field
                # A write to the database, so off the event loop.
                await run_in_threadpool(self.store, call)
