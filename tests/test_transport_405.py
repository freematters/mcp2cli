"""--transport auto must not let the SSE fallback's 405 mask the real failure."""

import json
import os
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import anyio
import httpx
import pytest

import mcp2cli


def _status_error(code):
    req = httpx.Request("GET", "http://x/mcp")
    return httpx.HTTPStatusError("boom", request=req, response=httpx.Response(code, request=req))


class TestIs405:
    def test_plain(self):
        assert mcp2cli._is_http_405(_status_error(405))
        assert not mcp2cli._is_http_405(_status_error(500))
        assert not mcp2cli._is_http_405(RuntimeError("x"))

    def test_inside_exception_group(self):
        group = BaseExceptionGroup("g", [ValueError("a"), _status_error(405)])
        assert mcp2cli._is_http_405(group)

    def test_chained(self):
        try:
            try:
                raise _status_error(405)
            except Exception as inner:
                raise RuntimeError("wrapped") from inner
        except RuntimeError as outer:
            assert mcp2cli._is_http_405(outer)


class TestRunAutoTransport:
    def _run(self, a, b):
        return anyio.run(mcp2cli._run_auto_transport, a, b)

    def test_streamable_success_skips_sse(self):
        calls = []

        async def a():
            calls.append("a")
            return 1

        async def b():
            calls.append("b")
            return 2

        assert self._run(a, b) == 1 and calls == ["a"]

    def test_falls_back_to_sse_when_streamable_fails(self):
        async def a():
            raise RuntimeError("no streamable")

        async def b():
            return "sse"

        assert self._run(a, b) == "sse"

    def test_sse_405_reports_the_streamable_error(self):
        async def a():
            raise RuntimeError("401 Unauthorized")

        async def b():
            raise _status_error(405)

        with pytest.raises(RuntimeError, match="401 Unauthorized") as exc:
            self._run(a, b)
        assert mcp2cli._is_http_405(exc.value.__cause__)

    def test_sse_other_error_is_still_reported(self):
        async def a():
            raise RuntimeError("streamable failed")

        async def b():
            raise ConnectionError("sse failed")

        with pytest.raises(ConnectionError):
            self._run(a, b)

    def test_both_405_keeps_the_sse_error(self):
        async def a():
            raise _status_error(405)

        async def b():
            raise _status_error(405)

        with pytest.raises(httpx.HTTPStatusError):
            self._run(a, b)


class TestPostOnlyEndpointEndToEnd:
    """A POST-only endpoint (GET -> 405) that rejects us with 401."""

    def test_error_is_the_401_not_the_405(self, tmp_path):
        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                self.send_response(405)
                self.send_header("Allow", "POST")
                self.send_header("Content-Length", "0")
                self.end_headers()

            def do_POST(self):
                self.rfile.read(int(self.headers.get("Content-Length") or 0))
                body = json.dumps({"error": "unauthorized"}).encode()
                self.send_response(401)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        httpd = HTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        try:
            env = dict(os.environ, MCP2CLI_CACHE_DIR=str(tmp_path / "c"),
                       MCP2CLI_CONFIG_DIR=str(tmp_path / "cfg"))
            r = subprocess.run(
                [sys.executable, "-m", "mcp2cli", "--mcp",
                 f"http://127.0.0.1:{httpd.server_address[1]}/mcp", "--list"],
                capture_output=True, text=True, env=env, timeout=60,
            )
        finally:
            httpd.shutdown()
            httpd.server_close()
        assert r.returncode == 1
        assert "401" in r.stderr and "--oauth" in r.stderr
        assert "405" not in r.stderr
