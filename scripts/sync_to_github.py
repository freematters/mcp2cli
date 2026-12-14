#!/usr/bin/env python3
"""One-way, history-preserving mirror of this repo to its public GitHub fork.

Sync model
----------
- Source: this GitLab repository (all branches + tags, full history).
- Destination: https://github.com/freematters/mcp2cli (a fork of
  knowsuchagency/mcp2cli), refs as declared in `.github-sync.toml`.
- **History is preserved.** Unlike freeman's mirror (which squashes each sync
  into one synthetic commit to hide internal commit metadata), this repo is a
  fork of an open-source project: keeping the shared upstream commit graph lets
  the GitHub side stay a real fork and keep pulling upstream further. Refs are
  only ever fast-forwarded/updated, never deleted (we don't push `--mirror`),
  so branches that only exist on GitHub are left untouched.
- Auth: either a plain token or a GitHub App.
  * `GITHUB_SYNC_TOKEN` — a token with push rights on the mirror repo (e.g. a
    fine-grained PAT scoped to `freematters/mcp2cli` with Contents: write).
  * otherwise, a GitHub App: sign a short-lived JWT with the App's private key
    and exchange it for an installation access token.
  Either way the resulting token is used as `x-access-token:<token>` for the
  HTTPS push.
  App env vars: `GITHUB_APP_ID`, `GITHUB_APP_INSTALLATION_ID`,
  `GITHUB_APP_PRIVATE_KEY` (PEM content, a file path, or `\\n`-escaped PEM).

Runs in CI on every push to a mirrored branch (see `.gitlab/ci/github-sync.yml`).
Local dry run (no credentials, no network writes):

    python scripts/sync_to_github.py --dry-run
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

import jwt

try:
    import tomllib  # py3.11+
except ImportError:  # py3.10 fallback (shared CI image)
    import tomli as tomllib

REPO_ROOT = Path(__file__).resolve().parent.parent
CONFIG_PATH = REPO_ROOT / ".github-sync.toml"


def load_config(path: Path) -> dict:
    with path.open("rb") as f:
        return tomllib.load(f)


def _redact(text: str) -> str:
    """Mask `user:token@` credentials embedded in a URL so CI logs (and any
    exception raised from a failed git command) never leak the installation
    token."""
    return re.sub(r"://[^/@\s]+@", "://***@", text)


def run(cmd: list[str], cwd: Path | None = None) -> None:
    print(f"$ {_redact(' '.join(cmd))}", flush=True)
    try:
        subprocess.run(cmd, check=True, cwd=cwd)
    except subprocess.CalledProcessError as e:
        # Replace credential-bearing argv before re-raising so an uncaught
        # traceback never prints the token embedded in the push URL.
        e.cmd = [_redact(c) for c in e.cmd]
        raise


def run_retry(
    cmd: list[str],
    cwd: Path | None = None,
    retries: int = 3,
    backoff: float = 5.0,
) -> None:
    """Like `run`, but retries transient failures (network blips) with
    exponential backoff. Re-running `git clone`/`git push` is safe: a repeated
    push is a no-op, a repeated clone restarts into the same target dir."""
    for attempt in range(1, retries + 1):
        try:
            run(cmd, cwd=cwd)
            return
        except subprocess.CalledProcessError:
            if attempt == retries:
                print(f"Command failed after {retries} attempts, giving up.", flush=True)
                raise
            wait = backoff * (2 ** (attempt - 1))
            print(
                f"Command failed (attempt {attempt}/{retries}); retrying in {wait:.0f}s...",
                flush=True,
            )
            time.sleep(wait)


def mint_installation_token(app_id: str, installation_id: str, pem: str) -> str:
    """Sign a JWT with the App's private key, exchange it for a ~1h installation
    access token usable as the password in HTTPS basic-auth for git."""
    now = int(time.time())
    # GitHub allows up to 10 min JWT lifetime; clock-skew safety on iat.
    payload = {"iat": now - 60, "exp": now + 9 * 60, "iss": app_id}
    app_jwt = jwt.encode(payload, pem, algorithm="RS256")
    req = urllib.request.Request(
        f"https://api.github.com/app/installations/{installation_id}/access_tokens",
        method="POST",
        headers={
            "Authorization": f"Bearer {app_jwt}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "mcp2cli-sync-bot",
        },
    )
    with urllib.request.urlopen(req, timeout=30) as resp:  # noqa: S310  # https only, constant template
        body = json.loads(resp.read().decode("utf-8"))
    return body["token"]


def read_private_key() -> str:
    """Accept the App key as PEM content, a `\n`-escaped PEM, or a file path
    (GitLab CI variable Type=File)."""
    raw = os.environ["GITHUB_APP_PRIVATE_KEY"]
    if "BEGIN" in raw:
        return raw.replace("\\n", "\n")
    if Path(raw).is_file():
        return Path(raw).read_text(encoding="utf-8")
    raise SystemExit("GITHUB_APP_PRIVATE_KEY is neither a PEM nor a valid file path.")


def resolve_token() -> str:
    """Return the token to push with.

    `GITHUB_SYNC_TOKEN` (a plain token — e.g. a fine-grained PAT) wins when set;
    otherwise we mint a GitHub App installation token from the App trio. A
    plain token is the fallback for repos whose org we don't administer, where
    we can't add the App to the mirror repository ourselves.
    """
    plain = os.environ.get("GITHUB_SYNC_TOKEN", "").strip()
    if plain:
        print("auth: GITHUB_SYNC_TOKEN", flush=True)
        return plain
    app_vars = ("GITHUB_APP_ID", "GITHUB_APP_INSTALLATION_ID", "GITHUB_APP_PRIVATE_KEY")
    missing = [name for name in app_vars if not os.environ.get(name)]
    if missing:
        raise SystemExit(
            "No push credentials: set GITHUB_SYNC_TOKEN, or set all of "
            + ", ".join(app_vars)
            + f" (missing: {', '.join(missing)})."
        )
    print("auth: GitHub App installation token", flush=True)
    return mint_installation_token(
        os.environ["GITHUB_APP_ID"],
        os.environ["GITHUB_APP_INSTALLATION_ID"],
        read_private_key(),
    )


def source_url() -> str:
    """Repository to mirror from. In CI this is `CI_REPOSITORY_URL` (job-token
    HTTPS, present without any extra config); locally it's the `origin` remote."""
    url = os.environ.get("CI_REPOSITORY_URL")
    if url:
        return url
    return subprocess.check_output(
        ["git", "-C", str(REPO_ROOT), "remote", "get-url", "origin"], text=True
    ).strip()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print source / target / refspecs but do not clone or push.",
    )
    args = parser.parse_args()

    cfg = load_config(CONFIG_PATH)
    target = cfg["target"]
    github_url: str = target["github_url"]
    refspecs: list[str] = target["refspecs"]

    src = source_url()
    print(f"source: {_redact(src)}", flush=True)
    print(f"target: {github_url}", flush=True)
    for rs in refspecs:
        print(f"refspec: {rs}", flush=True)

    if args.dry_run:
        print("dry run: nothing pushed.", flush=True)
        return 0

    token = resolve_token()
    push_url = github_url.replace("https://", f"https://x-access-token:{token}@", 1)

    with tempfile.TemporaryDirectory(prefix="ghsync-") as td:
        # `--bare` (not `--mirror`): we only need refs/heads + refs/tags and the
        # history behind them, mapped straight onto refs/heads + refs/tags.
        mirror = Path(td) / "repo.git"
        run_retry(["git", "clone", "--bare", src, str(mirror)])
        for refspec in refspecs:
            run_retry(["git", "-C", str(mirror), "push", push_url, refspec])

    print("done.", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
