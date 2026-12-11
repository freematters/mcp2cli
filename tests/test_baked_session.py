"""Session-backed baked tools (freeman patch).

A baked MCP tool (`mcp2cli @name ...`, and every `server add` entry) is served
by a persistent session daemon: the first call starts it lazily, later calls
reuse its connection, so the server sees one `initialize` instead of one per
invocation. `--no-session` (stored as ``"session": false``) keeps the old
connect-per-call behaviour, and records written before the field existed keep it
too.

Most tests drive the real CLI in subprocesses against an in-process HTTP MCP
server that counts `initialize` requests -- the observable difference between
the two modes.
"""

from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import MagicMock

import pytest

import mcp2cli
from _mcp_fixture import handle
from test_server_verbs import _seed_tokens

posix_only = pytest.mark.skipif(sys.platform == "win32", reason="POSIX process model")


# ---------------------------------------------------------------------------
# An HTTP MCP server that counts what it is asked
# ---------------------------------------------------------------------------


class _CountingServer:
    def __init__(self) -> None:
        self.initializes = 0
        self.tool_lists = 0
        self.authorization: list[str | None] = []
        self.expired = False  # answer 404 until the next `initialize`
        owner = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def _send(self, status, body=b"", ctype=None, extra=()):
                self.send_response(status)
                if ctype:
                    self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(body)))
                for key, value in extra:
                    self.send_header(key, value)
                self.end_headers()
                if body:
                    self.wfile.write(body)

            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                message = json.loads(self.rfile.read(length) or b"{}")
                method = message.get("method")
                if method == "initialize":
                    owner.initializes += 1
                    owner.authorization.append(self.headers.get("Authorization"))
                    owner.expired = False
                elif method == "tools/list":
                    owner.tool_lists += 1
                if method != "initialize" and owner.expired:
                    self._send(404)
                    return
                reply = handle(message)
                extra = [("Mcp-Session-Id", "test-session")]
                if reply is None:
                    self._send(202, extra=extra)
                else:
                    self._send(200, json.dumps(reply).encode(), "application/json", extra)

            def do_GET(self):
                self._send(405, b"", None, [("Allow", "POST, DELETE")])

            def do_DELETE(self):
                self._send(200)

            def log_message(self, *args):
                pass

        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self._httpd.server_address[1]}/mcp"
        threading.Thread(target=self._httpd.serve_forever, daemon=True).start()

    def close(self) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()


@pytest.fixture
def server():
    s = _CountingServer()
    yield s
    s.close()


@pytest.fixture
def env():
    """Environment for the CLI, rooted at a short path (AF_UNIX sockets)."""
    root = Path(tempfile.mkdtemp(prefix="m2s-", dir="/tmp" if os.path.isdir("/tmp") else None))
    e = dict(os.environ)
    e["MCP2CLI_CONFIG_DIR"] = str(root / "config")
    e["MCP2CLI_CACHE_DIR"] = str(root / "cache")
    e["MCP2CLI_BIN_DIR"] = str(root / "bin")
    for var in (
        "MCP2CLI_NAME_PREFIX", "MCP2CLI_OAUTH_STATE_DIR", "MCP2CLI_DEBUG",
        "MCP2CLI_SESSION_IDLE_TIMEOUT", "MCP2CLI_SESSION_START_TIMEOUT",
    ):
        e.pop(var, None)
    yield e
    sessions = root / "cache" / "sessions"
    for meta in sessions.glob("*.json"):
        _cli(e, "--session-stop", meta.stem)
    shutil.rmtree(root, ignore_errors=True)


def _cli(env, *args, input=None):
    return subprocess.run(
        [sys.executable, "-m", "mcp2cli", *args],
        capture_output=True, text=True, timeout=90, env=env, input=input,
    )


def _meta(env, baked: str) -> dict | None:
    path = Path(env["MCP2CLI_CACHE_DIR"]) / "sessions" / f"{baked}.json"
    try:
        return json.loads(path.read_text())
    except (OSError, json.JSONDecodeError):
        return None


def _add(env, name, url, *extra):
    r = _cli(env, "server", "add", name, "--url", url, *extra)
    assert r.returncode == 0, r.stderr
    return json.loads(r.stdout)


def _call(env, baked, message="hi"):
    return _cli(env, f"@{baked}", "echo", "--message", message)


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


def _wait_gone(pid: int, timeout: float = 10.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if not _alive(pid):
            return True
        time.sleep(0.1)
    return False


# ---------------------------------------------------------------------------
# Lazy start and reuse
# ---------------------------------------------------------------------------


@posix_only
class TestReuse:
    def test_first_call_starts_the_daemon_and_later_calls_reuse_it(self, env, server):
        added = _add(env, "srv", server.url)
        assert added["session"] is True
        assert _meta(env, "mcp-srv") is None  # nothing runs until it is used

        first = _call(env, "mcp-srv", "one")
        assert first.returncode == 0, first.stderr
        assert first.stdout.strip() == "one"
        meta = _meta(env, "mcp-srv")
        assert meta is not None and _alive(meta["pid"])

        for text in ("two", "three"):
            r = _call(env, "mcp-srv", text)
            assert r.returncode == 0, r.stderr
            assert r.stdout.strip() == text

        again = _meta(env, "mcp-srv")
        assert (again["pid"], again["created_at"]) == (meta["pid"], meta["created_at"])
        # One connection, one initialize -- however many calls were made.
        assert server.initializes == 1

    def test_stdout_carries_only_the_tool_result(self, env, server):
        _add(env, "srv", server.url)
        r = _call(env, "mcp-srv", "clean")
        assert (r.stdout, r.stderr) == ("clean\n", "")

    def test_parallel_cold_calls_start_one_daemon(self, env, server):
        _add(env, "srv", server.url)
        procs = [
            subprocess.Popen(
                [sys.executable, "-m", "mcp2cli", "@mcp-srv", "echo", "--message", str(i)],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env,
            )
            for i in range(4)
        ]
        results = [(p.communicate(timeout=90), p.returncode) for p in procs]
        assert [rc for _, rc in results] == [0, 0, 0, 0], results
        assert sorted(out.strip() for (out, _), _ in results) == ["0", "1", "2", "3"]
        assert server.initializes == 1

    def test_tool_list_is_cached_between_calls(self, env, server):
        _add(env, "srv", server.url)
        _call(env, "mcp-srv")
        cache = Path(env["MCP2CLI_CACHE_DIR"])
        cached = list(cache.glob("*_tools.json"))
        assert len(cached) == 1
        assert "echo" in {t["name"] for t in json.loads(cached[0].read_text())}
        # With the list cached, later calls do not ask the server for it again.
        assert _call(env, "mcp-srv", "x").returncode == 0
        assert server.tool_lists == 1

    def test_include_filter_and_listing_work_through_the_session(self, env, server):
        r = _cli(env, "bake", "create", "filt", "--mcp", server.url, "--include", "echo")
        assert r.returncode == 0, r.stderr
        listing = _cli(env, "@filt", "--list")
        assert listing.returncode == 0, listing.stderr
        assert "echo" in listing.stdout and "add-numbers" not in listing.stdout
        assert _meta(env, "filt") is not None

    def test_tool_error_exits_nonzero_and_keeps_the_session(self, env, server):
        _add(env, "srv", server.url)
        r = _cli(env, "@mcp-srv", "fail")
        assert r.returncode == 1 and r.stderr.startswith("Error:")
        pid = _meta(env, "mcp-srv")["pid"]
        assert _alive(pid)
        assert _call(env, "mcp-srv", "after").stdout.strip() == "after"
        assert _meta(env, "mcp-srv")["pid"] == pid


# ---------------------------------------------------------------------------
# Opting out, and records that predate the field
# ---------------------------------------------------------------------------


@posix_only
class TestFallbackAndCompat:
    def test_no_session_connects_on_every_call(self, env, server):
        added = _add(env, "plain", server.url, "--no-session")
        assert added["session"] is False
        cfg = json.loads((Path(env["MCP2CLI_CONFIG_DIR"]) / "baked.json").read_text())
        assert cfg["mcp-plain"]["session"] is False

        for i in range(3):
            assert _call(env, "mcp-plain", str(i)).returncode == 0
        assert _meta(env, "mcp-plain") is None
        assert server.initializes >= 3  # a fresh connection each call

    def test_record_without_the_field_keeps_the_old_behaviour(self, env, server):
        _add(env, "old", server.url)
        path = Path(env["MCP2CLI_CONFIG_DIR"]) / "baked.json"
        data = json.loads(path.read_text())
        del data["mcp-old"]["session"]  # what a pre-session registration looks like
        path.write_text(json.dumps(data))

        assert _call(env, "mcp-old").returncode == 0
        assert _meta(env, "mcp-old") is None
        listed = json.loads(_cli(env, "server", "list", "--json").stdout)["servers"][0]
        assert listed["session"] == {"enabled": False, "alive": False, "legacy": True}

        # Opting in is one command and starts working immediately.
        assert _cli(env, "bake", "update", "mcp-old", "--session").returncode == 0
        assert _call(env, "mcp-old").returncode == 0
        assert _meta(env, "mcp-old") is not None

    def test_session_is_refused_for_openapi_sources(self, env):
        r = _cli(env, "bake", "create", "api", "--spec", "https://x.test/spec.json", "--session")
        assert r.returncode == 1 and "only supported for MCP sources" in r.stderr
        ok = _cli(env, "bake", "create", "api", "--spec", "https://x.test/spec.json")
        assert ok.returncode == 0
        cfg = json.loads((Path(env["MCP2CLI_CONFIG_DIR"]) / "baked.json").read_text())
        assert cfg["api"]["session"] is False

    def test_flags_the_daemon_cannot_honour_use_the_direct_path(self, env, server):
        _add(env, "srv", server.url)
        r = _cli(env, "@mcp-srv", "--auth-header", "X-Extra:1", "echo", "--message", "direct")
        assert r.returncode == 0, r.stderr
        assert r.stdout.strip() == "direct"
        assert _meta(env, "mcp-srv") is None  # never touched the daemon

    def test_a_dead_server_is_reported_not_silently_retried_directly(self, env):
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        _add(env, "down", f"http://127.0.0.1:{port}/mcp")
        r = _call(env, "mcp-down")
        assert r.returncode == 1
        assert "could not start the session for 'mcp-down'" in r.stderr
        assert "cannot use MCP server" in r.stderr
        assert r.stdout == ""
        assert _meta(env, "mcp-down") is None


# ---------------------------------------------------------------------------
# Lifecycle
# ---------------------------------------------------------------------------


@posix_only
class TestLifecycle:
    def test_server_remove_stops_the_session(self, env, server):
        _add(env, "srv", server.url)
        _call(env, "mcp-srv")
        pid = _meta(env, "mcp-srv")["pid"]
        assert _alive(pid)

        r = _cli(env, "server", "remove", "srv")
        assert r.returncode == 0, r.stderr
        assert _wait_gone(pid)
        assert _meta(env, "mcp-srv") is None

    def test_bake_remove_stops_the_session(self, env, server):
        _cli(env, "bake", "create", "b", "--mcp", server.url)
        _cli(env, "@b", "echo", "--message", "x")
        pid = _meta(env, "b")["pid"]
        assert _cli(env, "bake", "remove", "b").returncode == 0
        assert _wait_gone(pid)

    def test_readding_with_force_replaces_the_daemon(self, env, server):
        _add(env, "srv", server.url)
        _call(env, "mcp-srv")
        old = _meta(env, "mcp-srv")["pid"]
        _add(env, "srv", server.url, "--force", "--header", "X-Tag:2")
        assert _wait_gone(old)
        assert _call(env, "mcp-srv").returncode == 0
        assert _meta(env, "mcp-srv")["pid"] != old

    def test_editing_the_config_restarts_the_daemon_on_next_use(self, env, server):
        _add(env, "srv", server.url)
        _call(env, "mcp-srv")
        old = _meta(env, "mcp-srv")["pid"]
        path = Path(env["MCP2CLI_CONFIG_DIR"]) / "baked.json"
        data = json.loads(path.read_text())
        data["mcp-srv"]["auth_headers"] = [["X-Tag", "changed"]]
        path.write_text(json.dumps(data))

        assert _call(env, "mcp-srv").returncode == 0
        assert _meta(env, "mcp-srv")["pid"] != old
        assert _wait_gone(old)
        assert server.initializes == 2

    def test_server_list_reports_session_state(self, env, server):
        _add(env, "srv", server.url)
        before = json.loads(_cli(env, "server", "list", "--json").stdout)["servers"][0]
        assert before["session"] == {"enabled": True, "alive": False}
        _call(env, "mcp-srv")
        after = json.loads(_cli(env, "server", "list", "--json").stdout)["servers"][0]
        assert after["session"]["enabled"] is True and after["session"]["alive"] is True
        assert after["session"]["pid"] == _meta(env, "mcp-srv")["pid"]
        table = _cli(env, "server", "list").stdout
        assert "alive" in table

    def test_idle_daemon_exits_and_the_next_call_starts_a_new_one(self, env, server):
        env["MCP2CLI_SESSION_IDLE_TIMEOUT"] = "2"
        _add(env, "srv", server.url)
        _call(env, "mcp-srv")
        pid = _meta(env, "mcp-srv")["pid"]
        assert _wait_gone(pid, timeout=15)
        assert _meta(env, "mcp-srv") is None

        r = _call(env, "mcp-srv", "back")
        assert r.returncode == 0 and r.stdout.strip() == "back"
        assert _meta(env, "mcp-srv")["pid"] != pid

    def test_server_side_session_expiry_reconnects_transparently(self, env, server):
        _add(env, "srv", server.url)
        _call(env, "mcp-srv", "warm")
        old = _meta(env, "mcp-srv")["pid"]

        server.expired = True  # the server forgot our session (HTTP 404)
        r = _call(env, "mcp-srv", "recovered")
        assert r.returncode == 0, r.stderr
        assert r.stdout.strip() == "recovered"
        assert _meta(env, "mcp-srv")["pid"] != old
        assert server.initializes == 2

    def test_a_vanished_daemon_is_restarted(self, env, server):
        _add(env, "srv", server.url)
        _call(env, "mcp-srv")
        pid = _meta(env, "mcp-srv")["pid"]
        os.kill(pid, 9)
        assert _wait_gone(pid)

        r = _call(env, "mcp-srv", "again")
        assert r.returncode == 0, r.stderr
        assert r.stdout.strip() == "again"


# ---------------------------------------------------------------------------
# OAuth inside the daemon
# ---------------------------------------------------------------------------


@posix_only
class TestOAuth:
    def test_daemon_authenticates_with_the_stored_tokens(self, env, server):
        _seed_tokens(env, server.url)
        _add(env, "oa", server.url, "--oauth")
        r = _call(env, "mcp-oa", "authed")
        assert r.returncode == 0, r.stderr
        assert r.stdout.strip() == "authed"
        assert server.authorization == ["Bearer TOK"]
        # ...and stays up on that credential for the following calls.
        _call(env, "mcp-oa", "again")
        assert server.initializes == 1

    def test_unauthorized_server_fails_fast_with_the_fix(self, env, server):
        _add(env, "oa", server.url, "--oauth")
        r = _call(env, "mcp-oa")
        assert r.returncode == 1
        assert "not authorized" in r.stderr
        assert "mcp2cli server auth oa" in r.stderr
        assert server.initializes == 0
        assert _meta(env, "mcp-oa") is None  # no daemon left hanging on a login

    def test_logout_stops_the_daemon_holding_the_old_tokens(self, env, server):
        _seed_tokens(env, server.url)
        _add(env, "oa", server.url, "--oauth")
        _call(env, "mcp-oa")
        pid = _meta(env, "mcp-oa")["pid"]
        r = _cli(env, "--mcp", server.url, "--auth-logout")
        assert r.returncode == 0, r.stderr
        assert _wait_gone(pid)


# ---------------------------------------------------------------------------
# Units: argv shape, daemon config, listener, provider
# ---------------------------------------------------------------------------


class TestBakedToArgv:
    def _cfg(self, **over):
        cfg = mcp2cli._baked_config_template("mcp", "https://mcp.example.com/mcp")
        cfg.update(over)
        return cfg

    def test_session_config_names_the_session_and_drops_the_source(self):
        cfg = self._cfg(
            auth_headers=[["X-Key", "k"]], env_vars={"A": "b"}, oauth=True,
            oauth_client_id="cid", transport="sse",
        )
        assert mcp2cli._baked_to_argv(cfg, "mcp-x") == ["--session", "mcp-x", "--cache-ttl", "3600"]

    def test_no_session_keeps_the_full_source_argv(self):
        argv = mcp2cli._baked_to_argv(self._cfg(session=False), "mcp-x")
        assert argv[:2] == ["--mcp", "https://mcp.example.com/mcp"]
        assert "--session" not in argv

    def test_missing_field_is_the_legacy_path(self):
        cfg = self._cfg()
        del cfg["session"]
        assert not mcp2cli._baked_uses_session(cfg)
        assert "--mcp" in mcp2cli._baked_to_argv(cfg, "mcp-x")

    def test_no_name_means_no_session_form(self):
        assert "--mcp" in mcp2cli._baked_to_argv(self._cfg())

    def test_spec_sources_never_use_a_session(self):
        cfg = mcp2cli._baked_config_template("spec", "https://x.test/spec.json")
        cfg["session"] = True
        assert "--spec" in mcp2cli._baked_to_argv(cfg, "x")

    @pytest.mark.parametrize(
        "argv, direct",
        [
            (["echo", "--message", "x"], False),
            (["--list"], False),
            (["--json", "echo"], False),
            (["--auth-status"], True),
            (["--oauth-start"], True),
            (["--root", "/tmp", "echo"], True),
            (["--auth-header", "A:b", "echo"], True),
            (["--session-stop", "x"], True),
            (["--transport", "sse", "echo"], True),
            # a tool parameter that collides with a global flag is the tool's
            (["deploy", "--env", "prod"], False),
        ],
    )
    def test_direct_only_flags(self, argv, direct):
        assert mcp2cli._argv_needs_direct_path(argv) is direct


class TestDaemonConfig:
    def test_oauth_fields_reach_the_daemon_config(self, monkeypatch):
        monkeypatch.setenv("FIXTURE_CID", "resolved-id")
        cfg = mcp2cli._baked_config_template("mcp", "https://mcp.example.com/mcp")
        cfg.update(
            oauth=True,
            oauth_client_id="env:FIXTURE_CID",
            oauth_client_secret="literal-secret",
            oauth_client_name="freeman",
            oauth_scope="read write",
            oauth_redirect_uri="http://localhost:3334/cb",
            oauth_flow="authorization_code",
            oauth_manual_callback=True,
            auth_headers=[["X-Key", "env:FIXTURE_CID"]],
        )
        config = mcp2cli._baked_session_config("mcp-x", cfg)
        assert config["oauth"] == {
            "server_url": "https://mcp.example.com/mcp",
            "client_id": "resolved-id",
            "client_secret": "literal-secret",
            "client_name": "freeman",
            "scope": "read write",
            "redirect_uri": "http://localhost:3334/cb",
            "flow": "authorization_code",
            "manual_callback": True,
        }
        assert config["auth_headers"] == [["X-Key", "resolved-id"]]
        assert config["is_stdio"] is False

    def test_fingerprint_changes_with_the_connection_not_the_cosmetics(self):
        base = mcp2cli._baked_config_template("mcp", "https://mcp.example.com/mcp")
        h = lambda **kw: mcp2cli._baked_session_config("mcp-x", {**base, **kw})["config_hash"]
        assert h() == h(description="renamed", include=["echo"], cache_ttl=5)
        assert h() != h(auth_headers=[["X", "1"]])
        assert h() != h(oauth=True)
        assert h() != h(transport="sse")

    def test_oauth_with_stdio_is_refused(self):
        cfg = mcp2cli._baked_config_template("mcp_stdio", "some-server")
        cfg["oauth"] = True
        with pytest.raises(mcp2cli._SessionStartError, match="not supported"):
            mcp2cli._baked_session_config("mcp-x", cfg)

    def test_session_start_passes_oauth_to_the_daemon_over_the_pipe(
        self, session_home, monkeypatch
    ):
        oauth = {"server_url": "https://example.test/mcp", "client_id": "cid"}
        process = MagicMock()

        def spawn(argv, **kwargs):
            mcp2cli._session_write_meta(
                mcp2cli._session_meta_path("o"),
                {"pid": 1, "endpoint": {"kind": "unix", "path": "unused"}},
            )
            return process

        monkeypatch.setattr(mcp2cli.subprocess, "Popen", spawn)
        mcp2cli.session_start(
            "o", "https://example.test/mcp", False, [], {},
            oauth=oauth, idle_timeout=60.0, config_hash="h",
        )
        payload = json.loads(process.stdin.write.call_args.args[0])
        assert payload["oauth"] == oauth
        assert payload["idle_timeout"] == 60.0
        assert payload["config_hash"] == "h"


class TestNonInteractiveProvider:
    def test_never_binds_a_listener_or_prompts(self, monkeypatch, tmp_path):
        monkeypatch.setattr(mcp2cli, "OAUTH_DIR", tmp_path / "oauth")

        def no_listener(*a, **k):
            raise AssertionError("a headless provider must not bind a callback port")

        monkeypatch.setattr(mcp2cli, "HTTPServer", no_listener)
        provider = mcp2cli.build_oauth_provider(
            "https://mcp.example.com/mcp", client_name="x", interactive=False
        )
        import anyio

        with pytest.raises(RuntimeError, match="non-interactive"):
            anyio.run(provider.context.redirect_handler, "https://auth.example/authorize")
        with pytest.raises(RuntimeError, match="server auth"):
            anyio.run(provider.context.callback_handler)


@posix_only
class TestListenerFallback:
    def test_overlong_socket_path_falls_back_to_loopback_tcp(self, monkeypatch, tmp_path):
        deep = tmp_path / ("d" * 60) / ("e" * 60)
        deep.mkdir(parents=True)
        monkeypatch.setattr(mcp2cli, "SESSIONS_DIR", deep)
        listener, endpoint = mcp2cli._session_listen("mcp-long")
        try:
            assert endpoint["kind"] == "tcp"
            assert endpoint["host"] == "127.0.0.1"
        finally:
            listener.close()

    def test_short_path_keeps_the_unix_socket(self, monkeypatch):
        short = Path(tempfile.mkdtemp(prefix="m2s-", dir="/tmp"))
        monkeypatch.setattr(mcp2cli, "SESSIONS_DIR", short)
        try:
            listener, endpoint = mcp2cli._session_listen("s")
            try:
                assert endpoint["kind"] == "unix"
            finally:
                listener.close()
        finally:
            shutil.rmtree(short, ignore_errors=True)
