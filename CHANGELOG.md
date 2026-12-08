# Changelog

## Unreleased — freeman-patches (on top of upstream 3.10.0)

### Added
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
