<p align="center">
  <img src="https://raw.githubusercontent.com/knowsuchagency/mcp2cli/main/assets/hero.png" alt="mcp2cli — one CLI for every API" width="700">
</p>

<h1 align="center">mcp2cli</h1>

<p align="center">
  Turn any MCP server, OpenAPI spec, or GraphQL endpoint into a CLI — at runtime, with zero codegen.<br>
  <strong>Save 96–99% of the tokens wasted on tool schemas every turn.</strong><br><br>
  <a href="https://www.orangecountyai.com/blog/mcp2cli-one-cli-for-every-api-zero-wasted-tokens"><strong>Read the full writeup →</strong></a>
</p>

## Install

```bash
# Run directly without installing
uvx mcp2cli --help

# Or install globally
uv tool install mcp2cli
```

## AI Agent Skill

mcp2cli ships with an installable [skill](https://skills.sh) that teaches AI coding agents (Claude Code, Cursor, Codex) how to use it. Once installed, your agent can discover and call any MCP server or OpenAPI endpoint — and even generate new skills from APIs.

```bash
npx skills add knowsuchagency/mcp2cli --skill mcp2cli
```

After installing, try prompts like:
- `mcp2cli --mcp https://mcp.example.com/sse` — interact with an MCP server
- `mcp2cli create a skill for https://api.example.com/openapi.json` — generate a skill from an API

## Usage

### MCP HTTP/SSE mode

```bash
# Connect to an MCP server over HTTP
mcp2cli --mcp https://mcp.example.com/sse --list

# Call a tool
mcp2cli --mcp https://mcp.example.com/sse search --query "test"

# With auth header
mcp2cli --mcp https://mcp.example.com/sse --auth-header "x-api-key:sk-..." \
  query --sql "SELECT 1"

# Force a specific transport (skip streamable HTTP fallback dance)
mcp2cli --mcp https://mcp.example.com/sse --transport sse --list

# Search tools by name or description (case-insensitive substring match)
mcp2cli --mcp https://mcp.example.com/sse --search "task"
```

`--search` implies `--list` and works across all modes (`--mcp`, `--spec`, `--graphql`, `--mcp-stdio`).

### OAuth authentication

APIs that require OAuth are supported out of the box — across MCP, OpenAPI, and GraphQL modes.
mcp2cli handles token acquisition, caching, and refresh automatically.

```bash
# Authorization code + PKCE flow (opens browser for login)
mcp2cli --mcp https://mcp.example.com/sse --oauth --list
mcp2cli --spec https://api.example.com/openapi.json --oauth --list
mcp2cli --graphql https://api.example.com/graphql --oauth --list

# Client credentials flow (machine-to-machine, no browser)
mcp2cli --spec https://api.example.com/openapi.json \
  --oauth-client-id "my-client-id" \
  --oauth-client-secret "my-secret" \
  list-pets

# With specific scopes
mcp2cli --graphql https://api.example.com/graphql --oauth --oauth-scope "read write" users

# Local spec file — use --base-url for OAuth discovery
mcp2cli --spec ./openapi.json --base-url https://api.example.com --oauth --list
```

Tokens are persisted in `~/.cache/mcp2cli/oauth/` so subsequent calls reuse existing tokens
and refresh automatically when they expire.

#### Headless hosts — no browser on the machine running mcp2cli

The default authorization-code flow starts a callback server on `127.0.0.1`, which only
works when the browser runs on the same machine. On a VPS over SSH or in a container,
add `--oauth-manual-callback`: mcp2cli prints the authorization URL instead of opening a
browser, and reads the redirect back from stdin.

```bash
mcp2cli --mcp https://mcp.linear.app/mcp --oauth --oauth-manual-callback --list
```

Open the printed URL in a browser on any machine, authorize, then paste the URL you land
on. That page will fail to load — nothing is listening on the loopback port — which is
expected; only its address matters, because it carries the `code` and `state` parameters.
PKCE and state verification are unchanged, so paste the URL unmodified.

#### Non-interactive / split OAuth (`--oauth-start`, `--oauth-finish`, `--auth-status`, `--auth-logout`)

For callers that cannot hold a process open on stdin (services, agents, CI) the
authorization can be split into two independent commands. Everything is JSON on
**stdout** (one object per command); stderr stays empty on success.

```bash
# A — begin: prints the URL, persists code_verifier + state (0600), exits immediately
mcp2cli --mcp https://mcp.example.com/mcp --oauth-start
# {"ok": true, "status": "authorization_required",
#  "authorization_url": "https://auth.example.com/authorize?...", "state": "...",
#  "redirect_uri": "http://127.0.0.1:41234/callback", "expires_at": 1767225600.0, ...}

# ...the user opens the URL; the browser lands on redirect_uri?code=...&state=...

# B — finish: any later process, given the redirect URL (or '-' to read it from stdin)
mcp2cli --mcp https://mcp.example.com/mcp --oauth-finish 'http://127.0.0.1:41234/callback?code=...&state=...'
mcp2cli --mcp https://mcp.example.com/mcp --oauth-code CODE --oauth-state STATE   # raw form

# Is this server authorized? (exit 0 yes, 10 no)
mcp2cli --mcp https://mcp.example.com/mcp --auth-status

# Forget this server: delete tokens, client registration (DCR) and pending state
mcp2cli --mcp https://mcp.example.com/mcp --auth-logout
# {"ok": true, "status": "logged_out", "server_url": "https://mcp.example.com/mcp"}
```

* `--auth-logout` is mutually exclusive with the other flags of this family, touches only
  that server's credentials (including a pending file relocated by
  `MCP2CLI_OAUTH_STATE_DIR`), and is idempotent: nothing to delete is still
  `logged_out`, exit 0. It never contacts the server (no token revocation).

* `--oauth-start` talks to the server once (an MCP `initialize` POST) so the SDK can
  discover the authorization server and register a client; no listener is bound and no
  browser is opened. If a valid token already exists it answers
  `{"status": "already_authorized", ...}` and writes nothing.
* The pending authorization (`pending.json`: state, PKCE verifier, redirect URI, discovered
  metadata) lives in `<cache>/oauth/<sha256(url)[:16]>/` and is valid for 30 minutes.
  `MCP2CLI_OAUTH_STATE_DIR` relocates it. `--oauth-finish` verifies `state`
  (constant-time), exchanges the code, stores the tokens exactly like the blocking flow and
  deletes the pending file. A failed exchange keeps it, so a redirect can be retried until
  it expires.
* Accepts the usual `--oauth-client-id/-secret/-scope/-redirect-uri/-client-name`; use
  `--oauth-flow authorization_code` for a confidential client. `client_credentials` has no
  interactive step and is rejected with `unsupported_flow`.
* The existing blocking `--oauth` / `--oauth-manual-callback` behaviour is unchanged. Add
  `--oauth-json` to make it print the URL as a JSON line
  `{"event": "authorization_url", "flow": "...", "url": "..."}` on **stderr**.

`--auth-status` output (never contains token values or the client secret):

```json
{"ok": true, "server_url": "...", "status": "valid", "authorized": true,
 "has_tokens": true, "valid": true, "expired": false,
 "expires_at": 1767225600.0, "expires_at_iso": "2026-01-01T00:00:00+00:00", "expires_in": 3412,
 "has_refresh_token": true, "scope": "...",
 "has_client_registration": true, "client_id": "...",
 "pending_authorization": false, "pending_expires_at": null}
```

`status` is one of `valid`, `expired_refreshable`, `expired`, `pending`, `none`;
`authorized` is true for `valid` and `expired_refreshable` (the next call refreshes).

Errors are `{"ok": false, "error": {"code", "message", "detail"?, "traceback"?}}`:
`message` is safe to show a user; `detail` is for logs; `traceback` appears only when
`MCP2CLI_DEBUG` is set. Exit codes:

| exit | `error.code` | meaning |
|---|---|---|
| 0 | – | success (`--auth-status`: authorized; `--auth-logout`: credentials removed or absent) |
| 1 | `internal_error` | unexpected failure |
| 2 | `usage` | bad flag combination / missing URL |
| 10 | (`--auth-status` only) | not authorized (output is still a normal `ok` object) |
| 11 | `no_pending_authorization` | `--oauth-finish` without a prior `--oauth-start` |
| 12 | `state_mismatch` | redirect does not match the pending authorization |
| 13 | `pending_expired` | pending authorization older than 30 min |
| 14 | `token_exchange_failed` | token endpoint rejected the code |
| 15 | `authorization_denied` | redirect carried `error=` |
| 16 | `invalid_redirect` | redirect has no `code`/`state` |
| 17 | `unsupported_flow` | client-credentials configuration |
| 18 | `no_auth_challenge` | server answered without requesting auth |
| 19 | `authorization_failed` | discovery/registration/network failure |

Not implemented: the device-code grant.

### Secrets from environment or files

Sensitive values (`--auth-header` values, `--oauth-client-id`, `--oauth-client-secret`) support
`env:` and `file:` prefixes to avoid passing secrets as CLI arguments (which are visible in
process listings):

```bash
# Read from environment variable
mcp2cli --mcp https://mcp.example.com/sse \
  --auth-header "Authorization:env:MY_API_TOKEN" \
  --list

# Read from file
mcp2cli --mcp https://mcp.example.com/sse \
  --oauth-client-secret "file:/run/secrets/client_secret" \
  --oauth-client-id "my-client-id" \
  --list

# Works with secret managers that inject env vars
fnox exec -- mcp2cli --mcp https://mcp.example.com/sse \
  --oauth-client-id "env:OAUTH_CLIENT_ID" \
  --oauth-client-secret "env:OAUTH_CLIENT_SECRET" \
  --list
```

### MCP stdio mode

```bash
# List tools from an MCP server
mcp2cli --mcp-stdio "npx @modelcontextprotocol/server-filesystem /tmp" --list

# Call a tool
mcp2cli --mcp-stdio "npx @modelcontextprotocol/server-filesystem /tmp" \
  read-file --path /tmp/hello.txt

# Or hand the whole argument object over as JSON, no shell pipe needed
mcp2cli --mcp-stdio "npx @modelcontextprotocol/server-filesystem /tmp" \
  read-file --req-json '{"path": "/tmp/hello.txt"}'

# Pass environment variables to the server process
mcp2cli --mcp-stdio "node server.js" --env API_KEY=sk-... --env DEBUG=1 \
  search --query "test"
```

### Raw tool definitions (`--schema`)

`--list` shows a token-cheap, flattened view of each tool's parameters. When you
need the exact wire contract — nested objects, `anyOf` branches, `default`,
`outputSchema` — ask for the raw definition instead:

```bash
# Global form: wire name, or the kebab-case name shown by --list
mcp2cli --mcp https://example.com/mcp --schema getUserProfile
mcp2cli --mcp https://example.com/mcp --schema get-user-profile

# After the tool name, including inside a session
mcp2cli --mcp https://example.com/mcp get-user-profile --schema
mcp2cli --session work get-user-profile --schema
```

The output is the server's own `tools/list` entry. Property names such as
`fooBar` stay `fooBar`, and `inputSchema` / `outputSchema` / `annotations` keep
their wire spelling — nothing is renamed or flattened.

Only MCP sources support `--schema`; `--spec` and `--graphql` reject it.

A tool with its own `schema` parameter keeps `--schema` for that parameter, so
use the global form (`--schema TOOL`) to see its definition.

### MCP roots and completion

Expose one or more filesystem roots when a server scopes operations to a
workspace. Paths are converted to `file://` URIs; explicit roots must also use
the `file://` scheme.

```bash
mcp2cli --mcp-stdio "npx @modelcontextprotocol/server-filesystem /tmp" \
  --root "$PWD" --root file:///var/shared --list
```

Request prompt-argument or resource-template completions with
`REF:ARG=PREFIX`:

```bash
mcp2cli --mcp https://example.com/mcp \
  --complete "greeting:name=San"
mcp2cli --mcp https://example.com/mcp \
  --complete "file:///docs/{topic}:topic=api"
```

Both options work when starting a persistent session; roots are retained by
the session daemon and completion requests can be sent through `--session`.

### Sessions — reuse one MCP connection

A one-shot call pays for starting the server and running `initialize` every
time. A named session keeps one daemon — and one MCP connection — alive and
routes later calls to it.

```bash
# Start a daemon that owns the connection
mcp2cli --session-start work --mcp-stdio "npx @modelcontextprotocol/server-filesystem ."

# Call tools through it — no reconnect, no re-initialize
mcp2cli --session work --list
mcp2cli --session work read-file --path ./README.md

# Inspect and stop
mcp2cli --session-list
mcp2cli --session-stop work
```

Sessions live under `~/.cache/mcp2cli/sessions` (override with
`MCP2CLI_CACHE_DIR`). The daemon is detached from the shell that started it,
so closing that terminal does not end the session.

How a client reaches the daemon depends on the platform:

| Platform | Transport | Notes |
|---|---|---|
| macOS, Linux | Unix domain socket (`<name>.sock`) | `sessions/` is `0700`, metadata `0600` |
| Windows | Loopback TCP on `127.0.0.1` | Windows CPython has no `socket.AF_UNIX` |

Every request carries a per-session token that the daemon generates on start,
so another local process cannot drive your session by connecting to its port.
`--session-stop` asks the daemon to exit over that same channel, which lets it
close the MCP server cleanly and delete its own files. Set
`MCP2CLI_SESSION_TRANSPORT=unix|tcp` to pin a transport instead of taking the
platform default.

### OpenAPI mode

```bash
# List all commands from a remote spec
mcp2cli --spec https://petstore3.swagger.io/api/v3/openapi.json --list

# Call an endpoint
mcp2cli --spec ./openapi.json --base-url https://api.example.com list-pets --status available

# With auth
mcp2cli --spec ./spec.json --auth-header "Authorization:Bearer tok_..." create-item --name "Test"

# POST with a JSON body given inline
mcp2cli --spec ./spec.json create-pet --req-json '{"name": "Fido", "tag": "dog"}'

# ...or piped to stdin
echo '{"name": "Fido", "tag": "dog"}' | mcp2cli --spec ./spec.json create-pet --stdin

# Flags given with --req-json/--stdin are merged into the JSON (a conflicting value is an error)
echo '{"name": "Fido"}' | mcp2cli --spec ./spec.json create-pet --tag dog --stdin

# Local YAML spec
mcp2cli --spec ./api.yaml --base-url http://localhost:8000 --list
```

### GraphQL mode

```bash
# List all queries and mutations from a GraphQL endpoint
mcp2cli --graphql https://api.example.com/graphql --list

# Call a query
mcp2cli --graphql https://api.example.com/graphql users --limit 10

# Call a mutation
mcp2cli --graphql https://api.example.com/graphql create-user --name "Alice" --email "alice@example.com"

# Override auto-generated selection set fields
mcp2cli --graphql https://api.example.com/graphql --fields "id name email" users

# With auth
mcp2cli --graphql https://api.example.com/graphql --auth-header "Authorization:Bearer tok_..." users
```

mcp2cli introspects the endpoint, discovers queries and mutations, auto-generates selection sets, and constructs parameterized queries with proper variable declarations. No SDL parsing, no code generation — just point and run.

### Bake mode — save connection settings

Tired of repeating `--spec`/`--mcp`/`--mcp-stdio` plus auth flags on every invocation? Bake them into a named configuration:

```bash
# Create a baked tool from an OpenAPI spec
mcp2cli bake create petstore --spec https://api.example.com/spec.json \
  --exclude "delete-*,update-*" --methods GET,POST --cache-ttl 7200

# Create a baked tool from an MCP stdio server
mcp2cli bake create myfs --mcp-stdio "npx -y @modelcontextprotocol/server-filesystem /tmp" \
  --include "search-*,list-*" --exclude "list-allowed-*"

# Use a baked tool with @ prefix — no connection flags needed
mcp2cli @petstore --list
mcp2cli @petstore list-pets --limit 10
mcp2cli @myfs --list                      # search-files, list-directory, list-directory-with-sizes
mcp2cli @myfs search-files --path /tmp --pattern "**/*.md"   # pattern is a glob, relative to --path

# Manage baked tools
mcp2cli bake list                         # show all baked tools
mcp2cli bake list --json                  # {"ok": true, "tools": [{name, source_type, source, transport, oauth, description?, wrapper_path?}]}
mcp2cli bake show petstore                # show config (secrets masked)
mcp2cli bake update petstore --cache-ttl 3600
mcp2cli bake remove petstore
mcp2cli bake install petstore             # creates ~/.local/bin/petstore wrapper
mcp2cli bake install petstore --dir ./scripts/  # install wrapper to custom directory
MCP2CLI_BIN_DIR=./scripts mcp2cli bake install petstore   # same, via env (--dir wins)
```

Filtering options:
- `--include` — comma-separated glob patterns to whitelist tools (e.g. `"list-*,get-*"`)
- `--exclude` — comma-separated glob patterns to blacklist tools (e.g. `"delete-*"`)
- `--methods` — comma-separated HTTP methods to allow (e.g. `"GET,POST"`, OpenAPI only)

Configs are stored in `~/.config/mcp2cli/baked.json` (mode `0600`; it can hold client
secrets). Override with `MCP2CLI_CONFIG_DIR`.

`bake install` refuses to overwrite (or write through a symlink onto) a file it did not
install, unless `--force`; `bake remove` likewise only deletes wrappers carrying mcp2cli's
marker. With `--dir`/`MCP2CLI_BIN_DIR` nothing is written under `~/.local/bin`.

`bake show` masks the credential values it knows about — the OAuth client secret and every `--auth-header` value — while leaving `env:`/`file:` references readable so the config stays diagnosable. Values baked in with `--env` are printed as stored, so scrub those before pasting the output if an env var carries a token.

### Session-backed baked tools — one connection for every call

A baked **MCP** tool (`bake create --mcp/--mcp-stdio`, and every `server add` entry) is
served by a persistent session daemon by default. The first `mcp2cli @name ...` starts the
daemon lazily (it connects and runs `initialize` once); every later call talks to it over
the local session socket instead of opening a new transport, so a call no longer pays a
fresh TLS handshake + `initialize` — only the tool call itself.

```bash
mcp2cli bake create myfs --mcp-stdio "npx -y @modelcontextprotocol/server-filesystem /tmp"
mcp2cli @myfs list-directory --path /tmp   # starts the daemon (named "myfs"), connects once
mcp2cli @myfs list-directory --path /tmp   # reuses it
mcp2cli --session-list                     # myfs   stdio   alive  PID=...
mcp2cli bake remove myfs                   # also stops the daemon
```

How it behaves:

* **Stored as `"session": true`** in the baked record; `bake create`/`server add` take
  `--session` (the default for MCP sources) or **`--no-session`**, and `bake update NAME
  --session|--no-session` switches an existing tool. `--no-session` is the way back to the
  old connect-per-call behaviour. OpenAPI baked tools never use sessions.
* **Records written before this field existed** have no `session` key and keep running
  per-call, exactly as before — nothing changes under an existing registration until you
  opt in (`bake update NAME --session`, or `server add NAME ... --force`). `server list
  --json` marks them `"session": {"enabled": false, "legacy": true, ...}`.
* **`@name` argv is `--session <name>`.** The source, headers, env, transport and OAuth
  settings live in the daemon, resolved (`env:`/`file:`) by the client when it starts it.
  A call that carries a flag the daemon cannot honour per call (`--root`, `--auth-header`,
  `--env`, `--transport`, `--oauth*`, `--auth-status`, `--auth-logout`, `--session*`) runs on
  the direct path instead.
* **Errors are real.** If the daemon cannot start (server unreachable, bad credentials,
  command not found) the call exits non-zero with the daemon's own message and the session
  log path; it never silently falls back to the slow path.
* **Reconfiguration is noticed.** `server add --force`, `bake create --force`, `bake
  update`, `bake remove` and `server remove` stop the daemon; editing `baked.json` (or a
  rotated `env:`/`file:` secret) makes the next call replace it, because the daemon records
  a fingerprint of the connection settings it was started with.
* **Self-healing.** A daemon that disappeared (idle expiry, crash) is started again; when
  the server forgot the session (HTTP 404 "Session terminated") or the connection broke,
  the daemon resets itself and a request that cannot have had a side effect (it never
  reached the server, or it is read-only) is re-sent once. A tool call that may already
  have run is *not* re-sent: it fails with the error and "run the command again".
* **Idle expiry.** A baked tool's daemon exits after `MCP2CLI_SESSION_IDLE_TIMEOUT`
  seconds without requests (default `1800`, `0` = never) so it cannot outlive its users;
  the next call starts a new one. `MCP2CLI_SESSION_START_TIMEOUT` (default `15`) bounds how
  long a start may take.
* **OAuth works in the daemon.** The daemon builds the same provider a foreground
  `--oauth` call does (`build_oauth_provider(..., interactive=False)`) from the baked
  `oauth_*` fields and uses it as the transport's `auth=`: stored tokens are used and
  refreshed in place. It never runs a login (it has no terminal and binds no callback
  port): an unauthorized server fails fast with `Authorize it first: mcp2cli server auth
  <name>`. A completed `server auth ... --redirect` or `--auth-logout` stops the matching
  daemon so it does not keep serving the old tokens.
* **The tool list is cached** on disk like the direct path (`--cache-ttl`, `--refresh`), so
  a call is a single request to the daemon.
* **Caveats.** Calls to one server are serialized by its daemon (the existing session
  behaviour), where per-call connections ran in parallel. A stdio server is one long-lived
  process started in the *first* caller's working directory and environment; use
  `--no-session` for servers that depend on the caller's cwd. The socket falls back to
  loopback TCP when the cache directory is too deep for an `AF_UNIX` path.

### Server verbs — register, list, authorize, remove in one namespace

`bake create` + `bake install` + the `--oauth-*` flags are three mental steps; the
`server` group collapses them into the four verbs a manager UI or agent actually
thinks in. Every verb prints one JSON object on **stdout** (stderr stays empty on
success):

```bash
# Register a server: writes its baked config AND installs its wrapper
mcp2cli server add figma --url https://mcp.figma.com/mcp --oauth
# {"ok": true, "name": "figma", "baked_name": "mcp-figma",
#  "source": "https://mcp.figma.com/mcp", "oauth": true, "session": true,
#  "wrapper_path": ".../bin/mcp-figma"}
mcp2cli server add internal --url https://mcp.internal/mcp --header "X-Team:core"
mcp2cli server add figma --url https://mcp.figma.com/mcp --oauth --force  # re-register

# List registered servers, each already carrying its credential state
mcp2cli server list --json
# {"ok": true, "servers": [{"name": "figma", "source_type": "mcp",
#   "source": "...", "oauth": true, "authorized": false, "wrapper_path": "...",
#   "session": {"enabled": true, "alive": false}}]}
mcp2cli server list                      # human table

# Authorize (split flow: no browser, no blocking)
mcp2cli server auth figma                # -> {"status": "authorization_required", "authorization_url": ...}
mcp2cli server auth figma --redirect 'http://127.0.0.1:41234/callback?code=...&state=...'
mcp2cli server auth figma --status       # exit 0 authorized / 10 not

# Remove; --purge-credentials also deletes the stored tokens/client registration
mcp2cli server remove figma
mcp2cli server remove figma --purge-credentials
```

* **Names are prefixed.** `<name>` (e.g. `figma`) must match `[a-z][a-z0-9-]*`; the
  stored baked tool is `<prefix><name>`. The prefix comes from
  **`MCP2CLI_NAME_PREFIX`** (default `mcp-`), so a caller can namespace its entries
  (e.g. `MCP2CLI_NAME_PREFIX=srv_`) without colliding with hand-made `bake` entries.
  `server list` and the other verbs only ever see entries carrying the prefix.
* **Why `server`:** the verbs all operate on one object — a registered MCP server
  (its baked config, its credentials, its wrapper). The name is only intercepted as
  the *first* argument, exactly like `bake`, so a tool that happens to be called
  `server` stays reachable as `mcp2cli --mcp URL server`.
* **`add` is `bake create` + `bake install` and nothing else.** It reuses the same
  functions in-process (no subprocess): one command writes the baked config *and*
  installs the `@<name>` wrapper (into `$MCP2CLI_BIN_DIR`, else `~/.local/bin`).
  Re-adding an existing name needs `--force`; that rewrites the connection settings
  but keeps the entry's baked OAuth client id/secret, and never touches the token
  cache (credentials live under the cache, keyed by URL). If the config is written but
  the wrapper install fails (e.g. a foreign file sits at the destination), the command
  exits `22` and tells you to re-run with `--force`.
* **`auth` is the split-OAuth flow, by name** — the same engine as
  `--oauth-start` / `--oauth-finish` / `--auth-status`, with the URL and any client
  settings read from the registered entry. Output shape and exit codes are identical.
* **`remove` is `bake remove`.** With `--purge-credentials` it runs the `--auth-logout`
  equivalent **first** (only for an HTTP source); if that fails the whole command aborts
  and the entry is left untouched.
* Directories are still located only by `MCP2CLI_CONFIG_DIR` / `MCP2CLI_CACHE_DIR` /
  `MCP2CLI_BIN_DIR`; no freeman-specific path is compiled in.

Exit codes for the group (the `--auth-status` code `10` also applies to
`server auth <name> --status`):

| exit | `error.code` | meaning |
|---|---|---|
| 0 | – | success |
| 2 | `usage` | bad flags / invalid name / unknown subcommand |
| 20 | `no_such_server` | `auth`/`remove` on an unregistered name |
| 21 | `server_exists` | `add` without `--force` on an existing name |
| 22 | `install_failed` | config written, wrapper not installed |
| 23 | `logout_failed` | `remove --purge-credentials` could not delete credentials; nothing changed |

### Usage-aware tool ranking

mcp2cli tracks tool invocations locally and uses that data to rank `--list` output, reducing token costs for LLM agents working with large servers.

```bash
# Default --list: ~1,400 tokens for 96 tools
mcp2cli @myapi --list

# Top 10 most-used tools, names only: ~20 tokens
mcp2cli @myapi --list --top 10 --compact

# Sort by most recently used
mcp2cli @myapi --list --sort recent

# Alphabetical sort
mcp2cli @myapi --list --sort alpha
```

When usage data exists for a source, `--list` defaults to sorting by call frequency. Otherwise insertion order is preserved. Usage data is stored in `~/.cache/mcp2cli/usage.json`.

### JSON output

`--json` forces **valid JSON on stdout for every command**, in every mode. It is the
machine-readable counterpart to the human-formatted default output, designed for LLM
agents and scripts that need to parse results reliably.

```bash
# --list emits a JSON array of command objects (name, description, parameters, ...)
mcp2cli --mcp https://mcp.example.com/sse --list --json
mcp2cli --spec ./openapi.json --list --json
mcp2cli --graphql https://api.example.com/graphql --list --json

# --list --json --compact emits a JSON array of names only
mcp2cli --mcp https://mcp.example.com/sse --list --json --compact

# MCP tool calls emit the FULL CallToolResult envelope — including
# structuredContent and isError, not just the flattened text. This surfaces the
# machine-readable result that modern MCP tools put in structuredContent.
mcp2cli --mcp https://mcp.example.com/sse --json search --query "test"
# { "content": [...], "structuredContent": {...}, "isError": false }

# OpenAPI / GraphQL calls emit the response as JSON (non-JSON bodies become a JSON string)
mcp2cli --spec ./openapi.json --json list-pets
mcp2cli --graphql https://api.example.com/graphql --json users
```

`--json` takes precedence over `--raw` and `--toon` (both of which can produce
non-JSON), so it always wins — that is what makes it a reliable "force JSON" switch.
Indentation follows the usual rule: pretty on a TTY or with `--pretty`, compact when piped.

### Output control

```bash
# Pretty-print JSON (also auto-enabled for TTY)
mcp2cli --spec ./spec.json --pretty list-pets

# Raw response body (no JSON parsing)
mcp2cli --spec ./spec.json --raw get-data

# Truncate large responses to first N records
mcp2cli --spec ./spec.json --head 5 list-records

# Pipe-friendly (compact JSON when not a TTY)
mcp2cli --spec ./spec.json list-pets | jq '.[] | .name'

# TOON output — token-efficient encoding for LLM consumption
# Best for large uniform arrays (40-60% fewer tokens than JSON)
mcp2cli --mcp https://mcp.example.com/sse --toon list-tags
```

### Caching

Specs and MCP tool lists are cached in `~/.cache/mcp2cli/` with a 1-hour TTL by default.

```bash
# Force refresh
mcp2cli --spec https://api.example.com/spec.json --refresh --list

# Custom TTL (seconds)
mcp2cli --spec https://api.example.com/spec.json --cache-ttl 86400 --list

# Custom cache key
mcp2cli --spec https://api.example.com/spec.json --cache-key my-api --list

# Override cache directory
MCP2CLI_CACHE_DIR=/tmp/my-cache mcp2cli --spec ./spec.json --list
```

Local file specs are never cached.

## CLI reference

```
mcp2cli [global options] <subcommand> [command options]

Source (mutually exclusive, one required):
  --spec URL|FILE       OpenAPI spec (JSON or YAML, local or remote)
  --mcp URL             MCP server URL (HTTP/SSE)
  --mcp-stdio CMD       MCP server command (stdio transport)
  --graphql URL         GraphQL endpoint URL

Options:
  --auth-header K:V       HTTP header (repeatable, value supports env:/file: prefixes)
  --base-url URL          Override base URL from spec
  --transport TYPE        MCP HTTP transport: auto|sse|streamable (default: auto)
  --env KEY=VALUE         Env var for MCP stdio server (repeatable)
  --root PATH|FILE_URI    Expose a filesystem root to an MCP server (repeatable)
  --complete SPEC         Complete an MCP prompt or resource-template argument
  --oauth                 Enable OAuth (authorization code + PKCE flow)
  --oauth-client-id ID    OAuth client ID (supports env:/file: prefixes)
  --oauth-client-secret S OAuth client secret (supports env:/file: prefixes)
  --oauth-scope SCOPE     OAuth scope(s) to request
  --oauth-manual-callback Print the auth URL and read the redirect from stdin
                          (for hosts with no reachable browser)
  --cache-key KEY         Custom cache key
  --cache-ttl SECONDS     Cache TTL (default: 3600)
  --refresh               Bypass cache
  --list                  List available subcommands
  --search PATTERN        Search tools by name or description (implies --list)
  --schema TOOL           Print one MCP tool's raw definition (inputSchema,
                          outputSchema, annotations) with wire names preserved
  --sort MODE             Sort --list output: usage|recent|alpha|default
  --top N                 Show only the top N tools in --list output
  --compact               Space-separated tool names only, no descriptions
  --verbose               Show full tool descriptions (unwrapped)
  --fields FIELDS         Override GraphQL selection set (e.g. "id name email")
  --pretty                Pretty-print JSON output
  --raw                   Print raw response body
  --json                  Force valid JSON output for every command (--list and tool
                          calls). MCP calls emit the full result envelope including
                          structuredContent. Takes precedence over --raw and --toon.
  --toon                  Encode output as TOON (token-efficient for LLMs)
  --head N                Limit output to first N records (arrays)
  --version               Show version

Bake mode:
  bake create NAME [opts]   Save connection settings as a named tool
  bake list                 List all baked tools
  bake show NAME            Show config (secrets masked)
  bake update NAME [opts]   Update a baked tool (--session/--no-session)
  bake remove NAME          Delete a baked tool
  bake install NAME         Create ~/.local/bin wrapper script
  @NAME [args]              Run a baked tool (e.g. mcp2cli @petstore --list)

Server verbs (freeman patch) — one namespace for register/list/auth/remove:
  server add NAME --url URL [--oauth] [--header NAME:VALUE] [--force]
  server list [--json]      List servers with credential state
  server auth NAME [--redirect URL | --status]
  server remove NAME [--purge-credentials]

  Entries are stored as '<prefix><name>'; the prefix is $MCP2CLI_NAME_PREFIX
  (default: mcp-). Each verb prints one JSON object on stdout and uses the
  exit codes in the "Server verbs" section.
```

Subcommands and their flags are generated dynamically from the spec or MCP server tool definitions. Run `<subcommand> --help` for details.

> For token savings analysis, architecture details, and comparison to Anthropic's Tool Search, see the **[full writeup on the OCAI blog](https://www.orangecountyai.com/blog/mcp2cli-one-cli-for-every-api-zero-wasted-tokens)**.

## Development

```bash
# Install with test + MCP deps
uv sync --extra test

# Run tests
uv run pytest tests/ -v

# Run just the token savings tests
uv run pytest tests/test_token_savings.py -v -s
```

### MCP SDK compatibility

mcp2cli works with **both major versions** of the MCP Python SDK (`mcp>=1.26,<3`),
so it never forces a resolver conflict with other tools in the same environment.
CI runs the suite against the declared floor, the latest 1.x, and the latest 2.x.

The two majors differ in ways that matter to a client — v2 renamed model fields
to snake_case, replaced `streamablehttp_client`, moved to `httpx2`, and dropped
the session-id element from the transport tuple. Those differences are confined
to a handful of helpers (`_mcp_attr`, `_mcp_dump`, `_streamable_streams`,
`_list_tools_page`, `_resource_uri`, `_authorization_code_result`); the rest of
the codebase is version-agnostic. The test fixtures speak the JSON-RPC wire
protocol directly and import no SDK, so they hold across majors.

---

## License

[MIT](LICENSE)
