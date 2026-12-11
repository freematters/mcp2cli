"""`server` verb group: add/list/auth/remove (freeman patch).

The group wraps the baked-tool machinery plus the split-OAuth engine behind a
single namespace so a passthrough shell never composes `bake create` +
`bake install` + the `--oauth-*` flags itself. Every verb emits one JSON object
on stdout with a stable exit code (README "server verbs").

The OAuth half is exercised end-to-end against the same in-process
authorization server the `--oauth-*` tests use, with each CLI step in its own
subprocess -- so `server auth` is verified for real, not against a mock.
"""

import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

import mcp2cli
from test_oauth_split import _AuthServer, _pending_files, _redirect

posix_only = pytest.mark.skipif(sys.platform == "win32", reason="POSIX permission bits")

URL = "https://mcp.example.com/mcp"


def run(env, *args, stdin=None):
    """Run `python -m mcp2cli ...`; parse stdout as JSON when it is JSON.

    A local copy of the split-OAuth helper that tolerates *any* stdout, since
    several `server` verbs (and plain `bake`) print prose/table output.
    """
    r = subprocess.run(
        [sys.executable, "-m", "mcp2cli", *args],
        capture_output=True,
        text=True,
        timeout=60,
        env=env,
        input=stdin,
    )
    try:
        out = json.loads(r.stdout) if r.stdout.strip() else None
    except json.JSONDecodeError:
        out = None
    return r, out


def _env(tmp_path, **extra):
    e = dict(os.environ)
    e["MCP2CLI_CACHE_DIR"] = str(tmp_path / "cache")
    e["MCP2CLI_CONFIG_DIR"] = str(tmp_path / "config")
    # Keep wrappers out of the real (read-only in CI sandboxes) ~/.local/bin.
    e["MCP2CLI_BIN_DIR"] = str(tmp_path / "bin")
    e.pop("MCP2CLI_NAME_PREFIX", None)
    e.pop("MCP2CLI_OAUTH_STATE_DIR", None)
    e.pop("MCP2CLI_DEBUG", None)
    e.update(extra)
    return e


def _baked(env):
    path = Path(env["MCP2CLI_CONFIG_DIR"]) / "baked.json"
    return json.loads(path.read_text()) if path.exists() else {}


def _oauth_key(url):
    return hashlib.sha256(url.encode()).hexdigest()[:16]


def _seed_tokens(env, url, *, expires_in=3600):
    """Write a valid-looking token set the way FileTokenStorage would."""
    d = Path(env["MCP2CLI_CACHE_DIR"]) / "oauth" / _oauth_key(url)
    d.mkdir(parents=True, exist_ok=True)
    (d / "tokens.json").write_text(
        json.dumps({"access_token": "TOK", "token_type": "Bearer", "expires_in": expires_in,
                    "refresh_token": "REF"})
    )
    (d / "tokens_meta.json").write_text(json.dumps({"expires_at": 9_999_999_999.0}))
    return d


@pytest.fixture
def auth_server():
    s = _AuthServer()
    yield s
    s.close()


# ---------------------------------------------------------------------------
# add
# ---------------------------------------------------------------------------


class TestAdd:
    def test_writes_prefixed_config_and_wrapper(self, tmp_path):
        env = _env(tmp_path)
        r, out = run(env, "server", "add", "figma", "--url", URL, "--oauth")
        assert r.returncode == 0, (r.stdout, r.stderr)
        assert r.stderr == ""
        assert out == {
            "ok": True,
            "name": "figma",
            "baked_name": "mcp-figma",
            "source": URL,
            "oauth": True,
            "session": True,
            "wrapper_path": str(tmp_path / "bin" / "mcp-figma"),
        }
        baked = _baked(env)
        assert list(baked) == ["mcp-figma"]
        cfg = baked["mcp-figma"]
        assert cfg["source_type"] == "mcp" and cfg["source"] == URL
        assert cfg["oauth"] is True
        wrapper = tmp_path / "bin" / "mcp-figma"
        assert mcp2cli._WRAPPER_MARKER in wrapper.read_text()
        assert "@mcp-figma" in wrapper.read_text()

    def test_name_prefix_is_configurable(self, tmp_path):
        env = _env(tmp_path, MCP2CLI_NAME_PREFIX="srv_")
        r, out = run(env, "server", "add", "api", "--url", URL)
        assert r.returncode == 0, r.stderr
        assert out["baked_name"] == "srv_api"
        assert list(_baked(env)) == ["srv_api"]
        assert (tmp_path / "bin" / "srv_api").exists()

    def test_headers_are_stored(self, tmp_path):
        env = _env(tmp_path)
        r, _ = run(
            env, "server", "add", "hdr", "--url", URL, "--header", "X-Key:abc"
        )
        assert r.returncode == 0, r.stderr
        assert _baked(env)["mcp-hdr"]["auth_headers"] == [["X-Key", "abc"]]

    def test_duplicate_requires_force(self, tmp_path):
        env = _env(tmp_path)
        run(env, "server", "add", "dup", "--url", URL)
        r, out = run(env, "server", "add", "dup", "--url", URL)
        assert r.returncode == 21
        assert out["ok"] is False and out["error"]["code"] == "server_exists"

    def test_force_rewrites_settings_but_keeps_credentials(self, tmp_path):
        env = _env(tmp_path)
        run(env, "server", "add", "keep", "--url", URL, "--oauth")
        # Simulate a baked DCR client (as `bake create --oauth-client-secret` would).
        path = Path(env["MCP2CLI_CONFIG_DIR"]) / "baked.json"
        baked = json.loads(path.read_text())
        baked["mcp-keep"]["oauth_client_id"] = "client-123"
        baked["mcp-keep"]["oauth_client_secret"] = "shh"
        path.write_text(json.dumps(baked))

        new_url = "https://mcp.example.com/v2"
        r, out = run(env, "server", "add", "keep", "--url", new_url, "--oauth", "--force")
        assert r.returncode == 0, r.stderr
        cfg = _baked(env)["mcp-keep"]
        assert cfg["source"] == new_url  # connection settings rewritten
        assert cfg["oauth_client_id"] == "client-123"  # credentials carried over
        assert cfg["oauth_client_secret"] == "shh"

    def test_invalid_name_is_usage_error(self, tmp_path):
        env = _env(tmp_path)
        r, out = run(env, "server", "add", "Bad_Name", "--url", URL)
        assert r.returncode == 2
        assert out["error"]["code"] == "usage"

    def test_missing_url_is_usage_error(self, tmp_path):
        env = _env(tmp_path)
        r, out = run(env, "server", "add", "x")
        assert r.returncode == 2
        assert out["error"]["code"] == "usage"

    def test_foreign_wrapper_needs_force(self, tmp_path):
        env = _env(tmp_path)
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        (bin_dir / "mcp-foreign").write_text("#!/bin/sh\necho mine\n")
        r, out = run(env, "server", "add", "foreign", "--url", URL)
        assert r.returncode == 22
        assert out["error"]["code"] == "install_failed"
        assert "--force" in out["error"]["message"]
        # The config was written; only the wrapper is missing (documented tradeoff).
        assert "mcp-foreign" in _baked(env)
        assert (bin_dir / "mcp-foreign").read_text() == "#!/bin/sh\necho mine\n"

    def test_install_failure_retry_with_force_succeeds(self, tmp_path):
        env = _env(tmp_path)
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        (bin_dir / "mcp-retry").write_text("foreign")
        assert run(env, "server", "add", "retry", "--url", URL)[0].returncode == 22
        r, out = run(env, "server", "add", "retry", "--url", URL, "--force")
        assert r.returncode == 0, r.stderr
        assert mcp2cli._WRAPPER_MARKER in (bin_dir / "mcp-retry").read_text()


# ---------------------------------------------------------------------------
# list
# ---------------------------------------------------------------------------


class TestList:
    def test_only_prefixed_entries_are_listed(self, tmp_path):
        env = _env(tmp_path)
        run(env, "server", "add", "a", "--url", URL)
        r, out = run(env, "server", "list", "--json")
        assert r.returncode == 0 and r.stderr == ""
        assert [s["name"] for s in out["servers"]] == ["a"]
        entry = out["servers"][0]
        assert entry["source_type"] == "mcp"
        assert entry["source"] == URL
        assert entry["oauth"] is False
        assert entry["authorized"] is False
        assert entry["wrapper_path"] == str(tmp_path / "bin" / "mcp-a")

    def test_authorized_reflects_credentials(self, tmp_path):
        env = _env(tmp_path)
        run(env, "server", "add", "fig", "--url", URL, "--oauth")
        _seed_tokens(env, URL)
        r, out = run(env, "server", "list", "--json")
        assert r.returncode == 0, r.stderr
        assert out["servers"][0]["authorized"] is True
        assert out["servers"][0]["status"] == "valid"

    def test_json_hides_unprefixed_bake_entries(self, tmp_path):
        env = _env(tmp_path)
        # A plain `bake create` entry (no prefix) must not leak into `server list`.
        run(env, "bake", "create", "plain", "--mcp", URL)
        r, out = run(env, "server", "list", "--json")
        assert r.returncode == 0, r.stderr
        assert out == {"ok": True, "servers": []}

    def test_table_output(self, tmp_path):
        env = _env(tmp_path)
        run(env, "server", "add", "a", "--url", URL)
        r = run(env, "server", "list")[0]
        assert r.returncode == 0
        assert r.stdout.startswith("Name") and "a" in r.stdout and "{" not in r.stdout

    def test_empty_table(self, tmp_path):
        env = _env(tmp_path)
        r = run(env, "server", "list")[0]
        assert r.returncode == 0 and "No registered servers" in r.stdout


# ---------------------------------------------------------------------------
# auth
# ---------------------------------------------------------------------------


class TestAuth:
    def test_full_flow_across_processes(self, auth_server, tmp_path):
        env = _env(tmp_path)
        run(env, "server", "add", "fig", "--url", auth_server.mcp_url, "--oauth")

        # start
        r, start = run(env, "server", "auth", "fig")
        assert r.returncode == 0, (r.stdout, r.stderr)
        assert start["ok"] is True and start["status"] == "authorization_required"
        assert start["authorization_url"] and start["state"]
        assert auth_server.token_forms == []

        # status: pending, exit 10
        r, mid = run(env, "server", "auth", "fig", "--status")
        assert r.returncode == 10
        assert mid["status"] == "pending"

        # finish
        r, fin = run(env, "server", "auth", "fig", "--redirect", _redirect(start))
        assert r.returncode == 0, (r.stdout, r.stderr)
        assert fin["status"] == "authorized" and fin["authorized"] is True
        assert _pending_files(env) == []

        # status: valid, exit 0
        r, st = run(env, "server", "auth", "fig", "--status")
        assert r.returncode == 0
        assert st["status"] == "valid" and st["authorized"] is True

    def test_auth_unknown_server(self, tmp_path):
        env = _env(tmp_path)
        r, out = run(env, "server", "auth", "nope", "--status")
        assert r.returncode == 20
        assert out["error"]["code"] == "no_such_server"

    def test_auth_uses_allowed_credentials_of_the_entry(self, auth_server, tmp_path):
        # Only entries whose config allows it should even reach the engine; a
        # non-oauth entry still authorizes (the flag is on the config, not a
        # gate) but the URL must be HTTP.
        env = _env(tmp_path)
        run(env, "server", "add", "fig", "--url", auth_server.mcp_url, "--oauth")
        r, out = run(env, "server", "auth", "fig")
        assert r.returncode == 0, r.stderr
        assert out["authorization_url"].startswith(auth_server.base)


# ---------------------------------------------------------------------------
# remove
# ---------------------------------------------------------------------------


class TestRemove:
    def test_removes_config_and_wrapper(self, tmp_path):
        env = _env(tmp_path)
        run(env, "server", "add", "gone", "--url", URL)
        wrapper = tmp_path / "bin" / "mcp-gone"
        assert wrapper.exists()
        r, out = run(env, "server", "remove", "gone")
        assert r.returncode == 0, r.stderr
        assert out["ok"] is True and out["wrapper"] == "removed"
        assert out["credentials_purged"] is False
        assert _baked(env) == {}
        assert not wrapper.exists()

    def test_remove_unknown(self, tmp_path):
        env = _env(tmp_path)
        r, out = run(env, "server", "remove", "nope")
        assert r.returncode == 20
        assert out["error"]["code"] == "no_such_server"

    def test_purge_credentials_removes_tokens(self, tmp_path):
        env = _env(tmp_path)
        run(env, "server", "add", "fig", "--url", URL, "--oauth")
        token_dir = _seed_tokens(env, URL)
        assert token_dir.exists()
        r, out = run(env, "server", "remove", "fig", "--purge-credentials")
        assert r.returncode == 0, r.stderr
        assert out["credentials_purged"] is True
        assert not (token_dir / "tokens.json").exists()
        assert _baked(env) == {}

    def test_purge_clears_credentials_of_an_http_source(self, tmp_path):
        # `--purge-credentials` is `--auth-logout` under the hood: it clears
        # whatever is stored for the URL, idempotently, even if the entry was
        # never registered with --oauth (a stray token may still be there).
        env = _env(tmp_path)
        run(env, "server", "add", "plain", "--url", URL)
        r, out = run(env, "server", "remove", "plain", "--purge-credentials")
        assert r.returncode == 0, r.stderr
        assert out["credentials_purged"] is True

    def test_logout_failure_aborts_and_keeps_entry(self, monkeypatch, capsys):
        # In-process so the failure can be injected. A purge that cannot delete
        # credentials must not proceed to delete the config.
        mcp2cli._save_baked_all(
            {"mcp-x": {"source_type": "mcp", "source": URL, "oauth": True}}
        )

        def boom(self):
            raise OSError("permission denied")

        monkeypatch.setattr(mcp2cli.FileTokenStorage, "clear_tokens", boom)
        with pytest.raises(SystemExit) as exc:
            mcp2cli._handle_server(["remove", "x", "--purge-credentials"])
        assert exc.value.code == 23
        out = json.loads(capsys.readouterr().out)
        assert out["ok"] is False and out["error"]["code"] == "logout_failed"
        assert mcp2cli._load_baked("mcp-x") is not None


# ---------------------------------------------------------------------------
# dispatch
# ---------------------------------------------------------------------------


class TestDispatch:
    def test_unknown_verb(self, tmp_path):
        env = _env(tmp_path)
        r, out = run(env, "server", "frobnicate")
        assert r.returncode == 2
        assert out["error"]["code"] == "usage"

    def test_bare_group_exits_nonzero(self, tmp_path):
        env = _env(tmp_path)
        r = run(env, "server")[0]
        assert r.returncode == 1
        assert "Usage: mcp2cli server" in r.stdout

    def test_help_exits_zero(self, tmp_path):
        env = _env(tmp_path)
        r = run(env, "server", "--help")[0]
        assert r.returncode == 0
        assert "server <command>" in r.stdout
