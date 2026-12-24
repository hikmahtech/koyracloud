# /// script
# requires-python = ">=3.12"
# dependencies = ["mcp==2.3.0"]
#
# [tool.uv]
# exclude-newer = "2026-12-10T00:00:00Z"
# ///
"""Talk to mcp/server.py with the official MCP client, in each protocol era.

Run: uv run --locked --script mcp/tests/conformance.py
The SDK is pinned with hashes in conformance.py.lock. It is only used here; it is
never installed next to the server.
"""
import asyncio
import http.server
import json
import os
import sys
import tempfile
import threading
from pathlib import Path

from mcp import Client
from mcp.client.stdio import StdioServerParameters

SERVER = Path(__file__).resolve().parents[1] / "server.py"
ANSWERS = {
    "/api/me": {"login": "token:reader", "is_admin": False, "scope": "read",
                "expires_at": "2099-01-01T00:00:00Z"},
    "/api/deploys/1/log": {"status": "failed", "log": "step 1\nboom"}}


class Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        body = json.dumps(ANSWERS.get(self.path)).encode()
        self.send_response(200 if self.path in ANSWERS else 404)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_):
        pass


async def check(home: str, mode: str, version: str) -> None:
    server = StdioServerParameters(
        command=sys.executable, args=["-I", str(SERVER), "--test-allow-http-loopback"],
        env={"HOME": home})
    async with Client(server, mode=mode, read_timeout_seconds=20) as client:
        assert client.protocol_version == version, client.protocol_version
        tools = (await client.list_tools()).tools
        assert len(tools) == 8 and all(t.annotations.read_only_hint for t in tools)
        good = await client.call_tool("koyra_deploy_log", {"deploy_id": 1})
        assert not good.is_error and "boom" in good.content[0].text
        bad = await client.call_tool("koyra_deploy_log", {"deploy_id": 0})
        assert bad.is_error
    print(f"ok: {mode} -> {version}")


def main() -> None:
    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    with tempfile.TemporaryDirectory() as home:
        folder = Path(home, ".config", "koyracloud")
        folder.mkdir(parents=True, mode=0o700)
        os.umask(0o077)
        (folder / "mcp-token").write_text("koyra_" + "x" * 43)
        (folder / "mcp-url").write_text(f"http://127.0.0.1:{httpd.server_port}")
        for mode, version in (("auto", "2026-07-28"), ("2026-07-28", "2026-07-28"),
                              ("legacy", "2025-11-25")):
            asyncio.run(check(home, mode, version))


if __name__ == "__main__":
    main()
