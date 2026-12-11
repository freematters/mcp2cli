# Changelog

## Unreleased — freeman-patches (on top of upstream 3.10.0)

### Added
- **Session-backed baked tools.** A baked MCP tool (`bake create --mcp/--mcp-stdio`,
  every `server add` entry) is now served by a persistent session daemon: the first
  `@name` call starts it lazily, later calls reuse its single connection (one TLS
  handshake + `initialize` instead of one per invocation).
  - New baked field `"session"` (default `true` for MCP sources); `--session` /
    `--no-session` on `bake create` and `server add`, and on `bake update`.
    **`--no-session` restores the old connect-per-call behaviour.** Records written
    before the field existed have no key and keep that behaviour until opted in.
  - `_baked_to_argv(config, name)` yields `--session <name>` (no `--mcp`/headers/oauth
    flags; the daemon holds them). Flags a daemon cannot honour per call (`--root`,
    `--auth-header`, `--env`, `--transport`, `--oauth*`, `--auth-status`, `--auth-logout`,
    `--session*`) run on the direct path.
  - The session daemon supports **OAuth**: `session_start(..., oauth={server_url,
    client_id, client_secret, client_name, scope, redirect_uri, flow,
    manual_callback})` builds the provider with the new
    `build_oauth_provider(..., interactive=False)` (headless: no callback listener, no
    browser, no prompt; stored tokens are used and refreshed, a missing login fails with
    `server auth <name>` guidance). Completing `server auth` or `--auth-logout` stops the
    OAuth daemons for that URL.
  - Lazy start under a per-session file lock (parallel cold calls start one daemon);
    startup failures exit non-zero with the daemon's own error and log path, no silent
    fallback. A reconfigured tool (`config_hash` mismatch) replaces its daemon.
  - Self-healing: dead/idle daemon restart; on server session loss the daemon resets and
    side-effect-free requests are re-sent once. `MCP2CLI_SESSION_IDLE_TIMEOUT` (default
    1800 s, 0 = never) and `MCP2CLI_SESSION_START_TIMEOUT` (default 15 s).
  - `bake remove`/`server remove`/`--force` re-registration/`bake update` stop the
    session. `server list` carries `session: {enabled, alive, pid?, legacy?}` per entry
    and `server add` reports `session`.
  - Session clients honour bake include/exclude and branding, the tool-list cache
    (`--cache-ttl`/`--refresh`), `--compact/--sort/--top` and `--head`.
  - Session sockets fall back to loopback TCP when the path would exceed `AF_UNIX`
    limits.
- **`server` verb group** — `mcp2cli server add|list|auth|remove`, the CLI face
  of freeman's `fm mcp`. It wraps the existing baked-tool machinery under one
  namespace (no new engine code):
  - `server add <name> --url <url> [--oauth] [--header Name:Value ...]
    [--oauth-client-name <n>] [--force]` = `bake create` + `bake install` in one
    in-process step (config written, then the `@<name>` wrapper installed);
    `--force` rewrites the connection settings but keeps the entry's baked
    OAuth client id/secret, and never touches the token cache.
  - `server list [--json]` lists only prefixed entries and carries each one's
    credential state (`authorized`, `status`) so callers need no extra
    `--auth-status` round trip.
  - `server auth <name>` / `--redirect <url>` / `--status` delegate to the
    existing split-OAuth engine with the URL and client settings read from the
    entry; output shape and exit codes unchanged.
  - `server remove <name> [--purge-credentials]` = `bake remove`; with
    `--purge-credentials` it runs the `--auth-logout` equivalent first and
    aborts (leaving the entry in place) if that fails.
  - Entries are named `<prefix><name>`; the prefix is configurable via the new
    **`MCP2CLI_NAME_PREFIX`** env var (default `mcp-`). Directories still come
    only from `MCP2CLI_CONFIG_DIR`/`CACHE_DIR`/`BIN_DIR`.
  - New stable exit codes: 20 `no_such_server`, 21 `server_exists`,
    22 `install_failed`, 23 `logout_failed`.
- **Split OAuth**: `--oauth-start` prints the authorization URL as JSON and persists
  `code_verifier`/`state` (`pending.json`, 0600, `MCP2CLI_OAUTH_STATE_DIR` overrides the
  location); `--oauth-finish <redirect>` (or `--oauth-code` + `--oauth-state`) completes the
  exchange from a different process. Existing blocking `--oauth` /
  `--oauth-manual-callback` unchanged.
- `--auth-status`: machine-readable credential state (valid/expired/refreshable, expiry,
  client registration, pending authorization); exit 0 authorized / 10 not.
- Structured output for the new commands: `{"ok": true, ...}` or
  `{"ok": false, "error": {"code", "message", "detail"}}` with stable exit codes;
  `--oauth-json` emits the URL of the blocking flows as a JSON line on stderr.
- `--auth-logout`: deletes the server's tokens, client registration (DCR) and pending
  authorization; prints `{"ok": true, "status": "logged_out", "server_url": ...}`, exit 0
  (idempotent; mutually exclusive with `--auth-status/--oauth-start/--oauth-finish`).
- `bake list --json`: `{"ok": true, "tools": [{name, source_type, source, transport, oauth,
  description?, wrapper_path?}]}`; no secrets. Without `--json` the table is unchanged.
- `bake install`: `MCP2CLI_BIN_DIR` default destination, `--force`.

### Changed
- `baked.json` is written atomically with mode 0600 (it can contain client secrets).
- `bake install` refuses to overwrite a file/symlink it did not install.

### Fixed
- `--transport auto`: when the streamable-http attempt failed and the SSE fallback was
  refused with `405 Method Not Allowed` (POST-only endpoints such as Figma's), the 405 hid
  the real error (e.g. 401 and its `--oauth` hint). The streamable error is reported now.
