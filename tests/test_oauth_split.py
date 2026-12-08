"""Split OAuth: --oauth-start / --oauth-finish / --auth-status (freeman patch).

A tiny in-process authorization server stands in for the real one so the whole
exchange -- discovery, dynamic registration, PKCE -- runs over real HTTP, with
each CLI step in its own subprocess (the point of the feature: the two halves
share nothing but what is on disk).
"""

import base64
import hashlib
import json
import os
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import parse_qs, urlparse

import pytest

import mcp2cli

posix_only = pytest.mark.skipif(sys.platform == "win32", reason="POSIX permission bits")


class _AuthServer:
    def __init__(self, *, token_status=200, expires_in=3600):
        self.token_forms = []
        self.registered = 0
        self.token_status = token_status
        self.expires_in = expires_in
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _send(self, status, payload, headers=None):
                data = json.dumps(payload).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                for k, v in (headers or {}).items():
                    self.send_header(k, v)
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):
                base = outer.base
                if self.path.startswith("/.well-known/oauth-protected-resource"):
                    self._send(200, {"resource": f"{base}/mcp", "authorization_servers": [base]})
                elif "oauth-authorization-server" in self.path:
                    self._send(
                        200,
                        {
                            "issuer": base,
                            "authorization_endpoint": f"{base}/authorize",
                            "token_endpoint": f"{base}/token",
                            "registration_endpoint": f"{base}/register",
                            "response_types_supported": ["code"],
                            "grant_types_supported": ["authorization_code", "refresh_token"],
                            "code_challenge_methods_supported": ["S256"],
                        },
                    )
                else:
                    self._send(404, {})

            def do_POST(self):
                n = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(n)
                if self.path == "/mcp":
                    if self.headers.get("Authorization") == "Bearer TOKEN-OK":
                        self._send(200, {"jsonrpc": "2.0", "id": 1, "result": {}})
                    else:
                        self._send(
                            401,
                            {"error": "unauthorized"},
                            {
                                "WWW-Authenticate": 'Bearer resource_metadata="'
                                f'{outer.base}/.well-known/oauth-protected-resource"'
                            },
                        )
                elif self.path == "/register":
                    outer.registered += 1
                    req = json.loads(body)
                    self._send(
                        201,
                        {
                            "client_id": "dcr-client",
                            "redirect_uris": req["redirect_uris"],
                            "grant_types": ["authorization_code", "refresh_token"],
                            "token_endpoint_auth_method": "none",
                        },
                    )
                elif self.path == "/token":
                    form = {k: v[0] for k, v in parse_qs(body.decode()).items()}
                    outer.token_forms.append(form)
                    if outer.token_status != 200:
                        self._send(outer.token_status, {"error": "invalid_grant"})
                        return
                    self._send(
                        200,
                        {
                            "access_token": "TOKEN-OK",
                            "token_type": "Bearer",
                            "refresh_token": "REFRESH",
                            "expires_in": outer.expires_in,
                        },
                    )
                else:
                    self._send(404, {})

        self.httpd = HTTPServer(("127.0.0.1", 0), Handler)
        self.base = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        self.mcp_url = f"{self.base}/mcp"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


@pytest.fixture
def server():
    s = _AuthServer()
    yield s
    s.close()


@pytest.fixture
def env(tmp_path):
    e = dict(os.environ)
    e["MCP2CLI_CACHE_DIR"] = str(tmp_path / "cache")
    e["MCP2CLI_CONFIG_DIR"] = str(tmp_path / "config")
    e.pop("MCP2CLI_OAUTH_STATE_DIR", None)
    e.pop("MCP2CLI_DEBUG", None)
    return e


def run(env, *args, stdin=None):
    r = subprocess.run(
        [sys.executable, "-m", "mcp2cli", *args],
        capture_output=True,
        text=True,
        timeout=60,
        env=env,
        input=stdin,
    )
    out = json.loads(r.stdout) if r.stdout.strip() else None
    return r, out


def _redirect(start_out, code="THE-CODE", state=None):
    state = state or start_out["state"]
    return f"{start_out['redirect_uri']}?code={code}&state={state}"


def _pending_files(env):
    return list((__import__("pathlib").Path(env["MCP2CLI_CACHE_DIR"]) / "oauth").glob("*/pending.json"))


class TestStartFinish:
    def test_full_split_flow_across_processes(self, server, env):
        # status before anything: not authorized, exit 10, machine-readable
        r, out = run(env, "--mcp", server.mcp_url, "--auth-status")
        assert r.returncode == 10
        assert out["authorized"] is False and out["status"] == "none"
        assert out["has_client_registration"] is False

        # A: start
        r, start = run(env, "--mcp", server.mcp_url, "--oauth-start")
        assert r.returncode == 0, r.stderr
        assert start["ok"] is True and start["status"] == "authorization_required"
        url = urlparse(start["authorization_url"])
        q = parse_qs(url.query)
        assert url.path == "/authorize"
        assert q["state"] == [start["state"]]
        assert q["code_challenge_method"] == ["S256"]
        assert "Traceback" not in r.stderr and r.stderr.strip() == ""
        # nothing was exchanged yet; the verifier is on disk, not in the output
        assert server.token_forms == []
        assert "code_verifier" not in r.stdout
        (pending,) = _pending_files(env)
        saved = json.loads(pending.read_text())
        assert saved["state"] == start["state"] and saved["code_verifier"]

        r, mid = run(env, "--mcp", server.mcp_url, "--auth-status")
        assert mid["status"] == "pending" and mid["pending_authorization"] is True
        assert mid["has_client_registration"] is True and mid["client_id"] == "dcr-client"
        assert r.returncode == 10

        # B: finish, in a brand-new process
        r, fin = run(env, "--mcp", server.mcp_url, "--oauth-finish", _redirect(start))
        assert r.returncode == 0, (r.stdout, r.stderr)
        assert fin["ok"] is True and fin["status"] == "authorized"
        assert fin["authorized"] and fin["valid"] and fin["has_refresh_token"]
        assert "TOKEN-OK" not in r.stdout

        (form,) = server.token_forms
        assert form["code"] == "THE-CODE"
        assert form["grant_type"] == "authorization_code"
        assert form["redirect_uri"] == start["redirect_uri"]
        digest = hashlib.sha256(form["code_verifier"].encode()).digest()
        assert base64.urlsafe_b64encode(digest).rstrip(b"=").decode() == q["code_challenge"][0]

        assert _pending_files(env) == []  # cleaned up
        r, st = run(env, "--mcp", server.mcp_url, "--auth-status")
        assert r.returncode == 0
        assert st["status"] == "valid" and st["authorized"] is True
        assert 3500 < st["expires_in"] <= 3600 and st["expires_at_iso"]
        assert st["pending_authorization"] is False

        # the token is actually usable by the normal request path
        r, again = run(env, "--mcp", server.mcp_url, "--oauth-start")
        assert r.returncode == 0 and again["status"] == "already_authorized"

    def test_finish_accepts_code_and_state(self, server, env):
        _, start = run(env, "--mcp", server.mcp_url, "--oauth-start")
        r, fin = run(
            env, "--mcp", server.mcp_url,
            "--oauth-code", "RAW-CODE", "--oauth-state", start["state"],
        )
        assert r.returncode == 0, r.stdout
        assert server.token_forms[0]["code"] == "RAW-CODE"

    def test_finish_reads_redirect_from_stdin(self, server, env):
        _, start = run(env, "--mcp", server.mcp_url, "--oauth-start")
        r, fin = run(
            env, "--mcp", server.mcp_url, "--oauth-finish", "-",
            stdin=_redirect(start) + "\n",
        )
        assert r.returncode == 0, r.stdout
        assert fin["status"] == "authorized"

    def test_finish_without_start(self, server, env):
        r, out = run(env, "--mcp", server.mcp_url, "--oauth-finish", "http://x/cb?code=a&state=b")
        assert r.returncode == 11
        assert out["ok"] is False and out["error"]["code"] == "no_pending_authorization"
        assert "message" in out["error"]

    def test_state_mismatch_is_rejected_and_keeps_pending(self, server, env):
        _, start = run(env, "--mcp", server.mcp_url, "--oauth-start")
        r, out = run(env, "--mcp", server.mcp_url, "--oauth-finish", _redirect(start, state="forged"))
        assert r.returncode == 12 and out["error"]["code"] == "state_mismatch"
        assert server.token_forms == []
        assert len(_pending_files(env)) == 1  # the legitimate redirect still works
        r, _ = run(env, "--mcp", server.mcp_url, "--oauth-finish", _redirect(start))
        assert r.returncode == 0

    def test_authorization_server_error_redirect(self, server, env):
        _, start = run(env, "--mcp", server.mcp_url, "--oauth-start")
        r, out = run(
            env, "--mcp", server.mcp_url, "--oauth-finish",
            "http://127.0.0.1:1/cb?error=access_denied&error_description=nope",
        )
        assert r.returncode == 15
        assert out["error"]["code"] == "authorization_denied"
        assert "nope" in out["error"]["message"]
        assert out["error"]["detail"] == "error=access_denied"

    def test_malformed_redirect(self, server, env):
        _, start = run(env, "--mcp", server.mcp_url, "--oauth-start")
        r, out = run(env, "--mcp", server.mcp_url, "--oauth-finish", "http://127.0.0.1:1/cb?foo=1")
        assert r.returncode == 16 and out["error"]["code"] == "invalid_redirect"

    def test_expired_pending(self, server, env):
        _, start = run(env, "--mcp", server.mcp_url, "--oauth-start")
        (pending,) = _pending_files(env)
        data = json.loads(pending.read_text())
        data["expires_at"] = time.time() - 1
        pending.write_text(json.dumps(data))
        r, out = run(env, "--mcp", server.mcp_url, "--oauth-finish", _redirect(start))
        assert r.returncode == 13 and out["error"]["code"] == "pending_expired"
        assert _pending_files(env) == []

    def test_token_exchange_failure_separates_message_and_detail(self, env):
        s = _AuthServer(token_status=400)
        try:
            _, start = run(env, "--mcp", s.mcp_url, "--oauth-start")
            r, out = run(env, "--mcp", s.mcp_url, "--oauth-finish", _redirect(start))
        finally:
            s.close()
        assert r.returncode == 14
        err = out["error"]
        assert err["code"] == "token_exchange_failed"
        assert "invalid_grant" in err["detail"] and "invalid_grant" not in err["message"]
        assert "traceback" not in err
        assert len(_pending_files(env)) == 1  # code is single use, but state survives for retry

    def test_debug_env_adds_traceback(self, env):
        env["MCP2CLI_DEBUG"] = "1"
        # unreachable server -> authorization_failed with traceback
        r, out = run(env, "--mcp", "http://127.0.0.1:9/mcp", "--oauth-start")
        assert r.returncode == 19
        assert out["error"]["code"] == "authorization_failed"
        assert "traceback" in out["error"]

    def test_unreachable_server_has_user_message_without_traceback(self, env):
        r, out = run(env, "--mcp", "http://127.0.0.1:9/mcp", "--oauth-start")
        assert r.returncode == 19
        assert out["error"]["message"] and out["error"]["detail"]
        assert "traceback" not in out["error"]
        assert "Traceback" not in r.stderr

    def test_state_dir_override(self, server, env, tmp_path):
        env["MCP2CLI_OAUTH_STATE_DIR"] = str(tmp_path / "state")
        _, start = run(env, "--mcp", server.mcp_url, "--oauth-start")
        assert _pending_files(env) == []
        (pending,) = list((tmp_path / "state").glob("*/pending.json"))
        r, fin = run(env, "--mcp", server.mcp_url, "--oauth-finish", _redirect(start))
        assert r.returncode == 0 and not pending.exists()

    @posix_only
    def test_pending_file_is_owner_only(self, server, env):
        old = os.umask(0o022)
        try:
            run(env, "--mcp", server.mcp_url, "--oauth-start")
        finally:
            os.umask(old)
        (pending,) = _pending_files(env)
        assert pending.stat().st_mode & 0o777 == 0o600
        assert pending.parent.stat().st_mode & 0o777 == 0o700


class TestUsage:
    def test_client_credentials_flow_is_unsupported(self, env):
        r, out = run(
            env, "--mcp", "http://127.0.0.1:9/mcp", "--oauth-start",
            "--oauth-client-id", "a", "--oauth-client-secret", "b",
        )
        assert r.returncode == 17 and out["error"]["code"] == "unsupported_flow"

    def test_mutually_exclusive(self, env):
        r, out = run(env, "--mcp", "http://127.0.0.1:9/mcp", "--oauth-start", "--auth-status")
        assert r.returncode == 2 and out["error"]["code"] == "usage"

    def test_stdio_rejected(self, env):
        r, out = run(env, "--mcp-stdio", "echo", "--auth-status")
        assert r.returncode == 2 and out["error"]["code"] == "usage"

    def test_code_requires_state(self, env):
        r, out = run(env, "--mcp", "http://127.0.0.1:9/mcp", "--oauth-code", "x")
        assert r.returncode == 2 and out["error"]["code"] == "usage"

    def test_new_flags_in_help(self, env):
        r = subprocess.run(
            [sys.executable, "-m", "mcp2cli", "--help"], capture_output=True, text=True, env=env
        )
        for flag in ("--oauth-start", "--oauth-finish", "--oauth-code", "--auth-status", "--oauth-json"):
            assert flag in r.stdout


class TestAuthStatus:
    def _seed(self, tmp_path, monkeypatch, *, expires_in, refresh=True, client=True, age=0):
        import anyio
        from mcp.shared.auth import OAuthClientInformationFull, OAuthToken

        monkeypatch.setattr(mcp2cli, "OAUTH_DIR", tmp_path / "oauth")
        storage = mcp2cli.FileTokenStorage("https://example.com/mcp")

        async def go():
            await storage.set_tokens(
                OAuthToken(
                    access_token="SECRET-AT",
                    token_type="Bearer",
                    refresh_token="SECRET-RT" if refresh else None,
                    expires_in=expires_in,
                )
            )
            if client:
                await storage.set_client_info(
                    OAuthClientInformationFull(
                        client_id="cid", redirect_uris=["http://127.0.0.1:1/cb"]
                    )
                )

        anyio.run(go)
        if age:
            storage._tokens_meta_path.write_text(
                json.dumps({"expires_at": time.time() - age})
            )

    def test_valid(self, tmp_path, monkeypatch):
        self._seed(tmp_path, monkeypatch, expires_in=3600)
        out = mcp2cli._oauth_status("https://example.com/mcp")
        assert out["status"] == "valid" and out["authorized"] and not out["expired"]
        assert out["has_client_registration"] and out["client_id"] == "cid"
        assert "SECRET" not in json.dumps(out)

    def test_expired_refreshable(self, tmp_path, monkeypatch):
        self._seed(tmp_path, monkeypatch, expires_in=3600, age=60)
        out = mcp2cli._oauth_status("https://example.com/mcp")
        assert out["status"] == "expired_refreshable"
        assert out["expired"] and out["authorized"] and not out["valid"]
        assert out["expires_in"] == 0

    def test_expired_without_refresh(self, tmp_path, monkeypatch):
        self._seed(tmp_path, monkeypatch, expires_in=3600, age=60, refresh=False)
        out = mcp2cli._oauth_status("https://example.com/mcp")
        assert out["status"] == "expired" and not out["authorized"]

    def test_no_expiry_info_counts_as_valid(self, tmp_path, monkeypatch):
        self._seed(tmp_path, monkeypatch, expires_in=None)
        out = mcp2cli._oauth_status("https://example.com/mcp")
        assert out["valid"] and out["expires_at"] is None and out["expires_in"] is None

    def test_nothing_cached(self, tmp_path, monkeypatch):
        monkeypatch.setattr(mcp2cli, "OAUTH_DIR", tmp_path / "oauth")
        out = mcp2cli._oauth_status("https://nowhere.example/mcp")
        assert out["status"] == "none" and not out["authorized"]
        assert out["has_client_registration"] is False


class TestBlockingFlowJsonEvents:
    def test_manual_callback_url_event_is_json_on_stderr(self, tmp_path, monkeypatch, capsys):
        import anyio

        monkeypatch.setattr(mcp2cli, "OAUTH_DIR", tmp_path / "oauth")
        provider = mcp2cli.build_oauth_provider(
            "https://as.example.com/mcp", manual_callback=True, json_events=True
        )
        anyio.run(provider.context.redirect_handler, "https://as.example.com/authorize?x=1")
        err = capsys.readouterr().err.strip().splitlines()
        assert len(err) == 1
        assert json.loads(err[0]) == {
            "event": "authorization_url",
            "flow": "manual_callback",
            "url": "https://as.example.com/authorize?x=1",
        }

    def test_default_manual_output_unchanged(self, tmp_path, monkeypatch, capsys):
        import anyio

        monkeypatch.setattr(mcp2cli, "OAUTH_DIR", tmp_path / "oauth")
        provider = mcp2cli.build_oauth_provider(
            "https://as.example.com/mcp", manual_callback=True
        )
        anyio.run(provider.context.redirect_handler, "https://as.example.com/authorize?x=1")
        assert "Open this URL in a browser" in capsys.readouterr().err


class TestAuthLogout:
    def test_logout_removes_tokens_client_and_pending(self, server, env):
        r, start = run(env, "--mcp", server.mcp_url, "--oauth-start")
        run(env, "--mcp", server.mcp_url, "--oauth-finish", _redirect(start))
        # authorized + client registered; start again leaves a pending file
        r, st = run(env, "--mcp", server.mcp_url, "--auth-status")
        assert st["authorized"] and st["has_client_registration"]
        cache = __import__("pathlib").Path(env["MCP2CLI_CACHE_DIR"]) / "oauth"
        (d,) = list(cache.iterdir())
        (d / "pending.json").write_text('{"state": "x"}')

        r, out = run(env, "--mcp", server.mcp_url, "--auth-logout")
        assert r.returncode == 0, r.stderr
        assert out == {"ok": True, "status": "logged_out", "server_url": server.mcp_url}
        assert sorted(p.name for p in d.iterdir()) == []

        r, st = run(env, "--mcp", server.mcp_url, "--auth-status")
        assert r.returncode == 10
        assert st["status"] == "none" and st["has_client_registration"] is False
        assert st["pending_authorization"] is False

    def test_logout_is_idempotent_and_scoped_to_one_server(self, server, env):
        r, out = run(env, "--mcp", "http://127.0.0.1:9/mcp", "--auth-logout")
        assert r.returncode == 0 and out["status"] == "logged_out"
        # other server's credentials survive
        r, start = run(env, "--mcp", server.mcp_url, "--oauth-start")
        run(env, "--mcp", server.mcp_url, "--oauth-finish", _redirect(start))
        run(env, "--mcp", "http://127.0.0.1:9/mcp", "--auth-logout")
        r, st = run(env, "--mcp", server.mcp_url, "--auth-status")
        assert r.returncode == 0 and st["authorized"] is True

    def test_logout_removes_relocated_pending(self, server, env, tmp_path):
        env = dict(env, MCP2CLI_OAUTH_STATE_DIR=str(tmp_path / "state"))
        run(env, "--mcp", server.mcp_url, "--oauth-start")
        assert list((tmp_path / "state").glob("*/pending.json"))
        r, out = run(env, "--mcp", server.mcp_url, "--auth-logout")
        assert r.returncode == 0
        assert not list((tmp_path / "state").glob("*/pending.json"))

    def test_logout_mutually_exclusive_and_stdio_rejected(self, env):
        r, out = run(env, "--mcp", "http://127.0.0.1:9/mcp", "--auth-logout", "--auth-status")
        assert r.returncode == 2 and out["error"]["code"] == "usage"
        r, out = run(env, "--mcp-stdio", "echo", "--auth-logout")
        assert r.returncode == 2 and out["error"]["code"] == "usage"

    def test_logout_in_help(self, env):
        r = subprocess.run(
            [sys.executable, "-m", "mcp2cli", "--help"], capture_output=True, text=True, env=env
        )
        assert "--auth-logout" in r.stdout
