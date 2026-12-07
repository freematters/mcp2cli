"""Baked-config file permissions and `bake install` safety (freeman patch)."""

import os
import sys
from pathlib import Path

import pytest

import mcp2cli

posix_only = pytest.mark.skipif(sys.platform == "win32", reason="POSIX permission bits")


@pytest.fixture
def baked(monkeypatch, tmp_path):
    cfg_dir = tmp_path / "config"
    monkeypatch.setattr(mcp2cli, "CONFIG_DIR", cfg_dir)
    monkeypatch.setattr(mcp2cli, "BAKED_FILE", cfg_dir / "baked.json")
    home = tmp_path / "home"
    (home / ".local" / "bin").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("MCP2CLI_BIN_DIR", raising=False)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    mcp2cli._save_baked_all(
        {"tool": {"source_type": "mcp", "source": "https://example.com/mcp"}}
    )
    return home


@posix_only
class TestBakedFileMode:
    def test_baked_file_is_0600_under_permissive_umask(self, monkeypatch, tmp_path):
        monkeypatch.setattr(mcp2cli, "BAKED_FILE", tmp_path / "c" / "baked.json")
        old = os.umask(0o022)
        try:
            mcp2cli._save_baked_all({"a": {"oauth_client_secret": "s3cret"}})
        finally:
            os.umask(old)
        assert (tmp_path / "c" / "baked.json").stat().st_mode & 0o777 == 0o600
        assert mcp2cli._load_baked("a") == {"oauth_client_secret": "s3cret"}

    def test_existing_world_readable_file_is_tightened(self, monkeypatch, tmp_path):
        path = tmp_path / "baked.json"
        path.write_text("{}")
        path.chmod(0o644)
        monkeypatch.setattr(mcp2cli, "BAKED_FILE", path)
        mcp2cli._save_baked_all({"a": {}})
        assert path.stat().st_mode & 0o777 == 0o600

    def test_no_temp_files_left_behind(self, monkeypatch, tmp_path):
        monkeypatch.setattr(mcp2cli, "BAKED_FILE", tmp_path / "baked.json")
        mcp2cli._save_baked_all({"a": {}})
        assert [p.name for p in tmp_path.iterdir()] == ["baked.json"]


class TestInstallDestination:
    def test_dir_never_touches_default_location(self, baked, tmp_path):
        target = tmp_path / "mybin"
        mcp2cli._bake_install(["tool", "--dir", str(target)])
        assert (target / "tool").exists()
        assert list((baked / ".local" / "bin").iterdir()) == []

    def test_env_dir_is_the_default_destination(self, baked, tmp_path, monkeypatch):
        target = tmp_path / "envbin"
        monkeypatch.setenv("MCP2CLI_BIN_DIR", str(target))
        mcp2cli._bake_install(["tool"])
        assert (target / "tool").exists()
        assert list((baked / ".local" / "bin").iterdir()) == []

    def test_dir_flag_beats_env(self, baked, tmp_path, monkeypatch):
        monkeypatch.setenv("MCP2CLI_BIN_DIR", str(tmp_path / "envbin"))
        mcp2cli._bake_install(["tool", "--dir", str(tmp_path / "flagbin")])
        assert (tmp_path / "flagbin" / "tool").exists()
        assert not (tmp_path / "envbin").exists()

    def test_refuses_to_overwrite_foreign_file(self, baked, tmp_path, capsys):
        target = tmp_path / "bin"
        target.mkdir()
        foreign = target / "tool"
        foreign.write_text("#!/bin/sh\necho mine\n")
        with pytest.raises(SystemExit) as exc:
            mcp2cli._bake_install(["tool", "--dir", str(target)])
        assert exc.value.code == 1
        assert foreign.read_text() == "#!/bin/sh\necho mine\n"
        assert "not installed by mcp2cli" in capsys.readouterr().err

    @posix_only
    def test_refuses_to_write_through_foreign_symlink(self, baked, tmp_path):
        target = tmp_path / "bin"
        target.mkdir()
        precious = tmp_path / "precious"
        precious.write_text("keep")
        (target / "tool").symlink_to(precious)
        with pytest.raises(SystemExit):
            mcp2cli._bake_install(["tool", "--dir", str(target)])
        assert precious.read_text() == "keep"

    def test_force_replaces_foreign_file(self, baked, tmp_path):
        target = tmp_path / "bin"
        target.mkdir()
        (target / "tool").write_text("foreign")
        mcp2cli._bake_install(["tool", "--dir", str(target), "--force"])
        assert mcp2cli._WRAPPER_MARKER in (target / "tool").read_text()

    def test_reinstall_over_our_own_wrapper_is_fine(self, baked, tmp_path):
        mcp2cli._bake_install(["tool", "--dir", str(tmp_path / "bin")])
        mcp2cli._bake_install(["tool", "--dir", str(tmp_path / "bin")])
        assert mcp2cli._WRAPPER_MARKER in (tmp_path / "bin" / "tool").read_text()

    def test_remove_leaves_foreign_file_in_custom_dir(self, baked, tmp_path):
        target = tmp_path / "bin"
        mcp2cli._bake_install(["tool", "--dir", str(target)])
        # someone replaces our wrapper with their own program
        (target / "tool").write_text("#!/bin/sh\necho theirs\n")
        mcp2cli._bake_remove(["tool"])
        assert (target / "tool").read_text() == "#!/bin/sh\necho theirs\n"
        assert mcp2cli._load_baked("tool") is None

    def test_config_and_cache_env_vars_still_honored(self, tmp_path):
        import subprocess

        env = dict(os.environ, MCP2CLI_CONFIG_DIR=str(tmp_path / "cfg"),
                   MCP2CLI_CACHE_DIR=str(tmp_path / "cache"))
        r = subprocess.run(
            [sys.executable, "-m", "mcp2cli", "bake", "create", "x",
             "--mcp", "https://example.com/mcp"],
            capture_output=True, text=True, env=env, timeout=30,
        )
        assert r.returncode == 0, r.stderr
        assert (tmp_path / "cfg" / "baked.json").stat().st_mode & 0o777 == 0o600
