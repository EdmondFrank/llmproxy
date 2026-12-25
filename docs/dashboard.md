# Usage dashboard

Install libevent 2.1 alongside the gateway build dependencies. Build with `zig build -Doptimize=ReleaseSafe`. First [initialize the history schema](../migration/TOKEN_USAGE.md) in an existing private WAL ledger. Choose one mode per port.

## Embedded (optional)

Add `"dashboard": {"enabled": true, "port": 9072}` at the top level of the gateway config. Set `usage_db` and inject an independent `LLMPROXY_DASHBOARD_TOKEN` (32–256 printable ASCII characters without spaces) into the gateway environment. Run `llmproxy config check --config FILE`, then `llmproxy serve --config FILE`. No second process is needed.

The dashboard defaults to `127.0.0.1`. To add a separate tunnel listener, set `"wireguard": true` inside `dashboard` alongside `"enabled": true`. This requires `server.wireguard` and uses the same verified macOS service and address. Losing the tunnel leaves only loopback. It uses a dedicated thread and read-only ledger connections, but shares process memory and failures with inference. The port defaults to 9072 and must differ from the inference port. Missing or reused credentials and bind failures prevent startup. Restart to change the dashboard listener or token. Omit `dashboard` or set `enabled` to false to disable it.

## Standalone (process isolation or WireGuard)

Run the dashboard separately for credential isolation or independent restarts. It reads `usage_db` and optionally `admin_socket` from the gateway config without resolving provider credentials.

Inject `LLMPROXY_DASHBOARD_TOKEN` from your secret manager of choice. For example, with [`envless`](https://github.com/biliboss/envless):

```sh
# Set ENVLESS_ROOT to your vault directory if it is not the current directory.
export ENVLESS_ROOT="${ENVLESS_ROOT:-$HOME/.config/llmproxy-vault}"
envless exec --env=llmproxy-dashboard -- \
  zig-out/bin/llmproxy dashboard --config /path/to/private/gateway.json --port 9072
```

Alternatively export `LLMPROXY_DASHBOARD_TOKEN` directly from your own secret manager. Provision an independent random `LLMPROXY_DASHBOARD_TOKEN` (32–256 characters); never reuse a gateway inference token or a provider key.

## Using either mode

Open `http://127.0.0.1:9072/dashboard` using the literal address. In standalone mode, add `--wireguard` only with a configured macOS WireGuard service. HTTP relies on loopback or the encrypted tunnel; never expose it through a public proxy. The static shell is public; data requires an eight-hour HttpOnly session cookie and per-session header held in tab storage. Sign out before leaving a shared browser. Sessions are scoped to the listener and lost on dashboard restart. No inference credentials are accepted as substitutes.

On macOS, `integrations/dashboard-login` opens the dashboard, and `integrations/dashboard-login --copy` copies `LLMPROXY_DASHBOARD_TOKEN` from an envless scope into the clipboard for 60 seconds (set `LLMPROXY_DASHBOARD_URL`, `LLMPROXY_DASHBOARD_ENV`, or `LLMPROXY_ENVLESS_ROOT` to override defaults). Clipboard managers may retain copied material.

Dates are inclusive UTC; weeks start Monday. The overview compares equal-length prior intervals where available. Select a source to separate imported daily aggregates from native completions. Distinct providers remain distinct even when they share an upstream origin. Costs sum known estimates only, not invoices. Check priced coverage before comparing. Requests shows native rows only (50 per page, sorting within page). System reads fixed `/admin/status`; Migration shows global changes and last successful check. Neither follows usage filters. Auto-refresh runs each minute in visible tabs.

Exports follow filters, not the selected table. JSON preserves original labels; CSV neutralizes formula prefixes. Narrow the interval if exceeding 4,000 groups or the browser export budget (50,000 rows / approximately 12 MiB). Treat downloaded files as private. The CLI supports larger exports.

The **Logs** tab requires [opt-in access logging](logging.md) on 0.9.2 or newer. It includes failed and cancelled requests, unlike the Requests tab.

## Dashboard memory and metrics

The first authenticated log query lazily allocates one 1 MiB tail buffer and an in-memory SQLite parser on the dashboard event thread. The parser resets and clears bindings after each request, and the buffer is wiped over its used range. Every query reopens and validates the current log files, including rotated archives. HTTP analytics reuse one read-only, query-only SQLite connection on the dashboard thread. The reader uses a 1 MiB page-cache target, not a hard process memory limit. Each query prepares and finalizes its own statement and clears the progress handler before returning the reader to the cache. No read transaction is retained, so new commits are visible and idle readers do not pin WAL checkpoints. CLI exports and migrations keep independent connections.

The reader checks the canonical path, device, inode, ownership, permissions and link count before reuse and after a successful query. A changed file invalidates the connection; unsafe paths fail closed. A failed query discards the reader rather than retrying it. If the SQLite VFS cannot check for moved files, the connection is not cached. Always stop writers and reconcile WAL files before replacing a ledger.

The gateway's private admin `/metrics` endpoint reports:

- `llmproxy_process_resident_bytes`: current process RSS on macOS and Linux when available, not peak or live heap bytes.
- `llmproxy_usage_db_cache_bytes`: sampled SQLite writer cache bytes, updated as the queue drains or every 128 writes. This excludes reader caches.
- `llmproxy_dashboard_reader_cache_bytes`: SQLite reader cache bytes sampled after successful HTTP analytics queries, zero when no reader is cached.
- `llmproxy_dashboard_scratch_bytes`: retained log buffer capacity, excluding SQLite and HTTP overhead.
- `llmproxy_dashboard_queries_total` and `llmproxy_dashboard_query_errors_total`: authenticated usage and migration queries reaching dispatch, and their 5xx responses. Client errors are not server errors.
- `llmproxy_dashboard_query_duration_seconds_sum` and `_count`: cumulative processing time and query count, excluding network delivery.

Dashboard counters are process-local. With a standalone dashboard, the gateway cannot report that other process's memory or query activity. No query parameters or credentials are included.

## Qualification

`zig build test` includes isolated migration and HTTP tests. For a browser smoke test, install Playwright (or point `LLMPROXY_PLAYWRIGHT_REQUIRE` at any `package.json` whose `node_modules` provides `playwright`) and run Chrome:

```sh
npm install --no-save playwright
DASHBOARD_BROWSER=1 python3 tests/dashboard.py zig-out/bin/llmproxy
# Optional: resolve Playwright from an existing checkout instead:
# LLMPROXY_PLAYWRIGHT_REQUIRE=/path/to/checkout/package.json DASHBOARD_BROWSER=1 python3 tests/dashboard.py zig-out/bin/llmproxy
```

Run `python3 bench/qualify.py --dashboard` for synthetic dashboard contention alongside streaming load against local mock providers.
