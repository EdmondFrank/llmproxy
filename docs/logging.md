# Gateway access logging · 0.9.2

Opt in with top-level `"access_log": true` alongside `usage_db`. Disabled by default. The gateway and dashboard must both run a build supporting this option and read the same config. Upgrade any scheduled usage importer binary too: older strict parsers reject the new field. Changing the flag requires process replacement, not hot reload; preserve the old config and binary for rollback.

Logs are named by appending `.access.jsonl` to the ledger filename. Point `root` at the private directory holding your `usage_db` ledger:

```sh
root=/path/to/private/ledger-dir
tail -F "$root/usage.sqlite.access.jsonl"
# Recent failures and cancellations:
tail -n 500 "$root/usage.sqlite.access.jsonl" | jq -c 'select(.outcome != "completed")'
# Dropped records (since process start):
curl -q --noproxy '*' -fsS --unix-socket /path/to/private/admin.sock http://localhost/metrics | grep llmproxy_access_log_dropped_total
```

Service-manager lifecycle logs (stdout/stderr from your init system) are separate from this access log. This feature does not log dashboard sign-ins or importer actions.

## Interpreting a record

One record is queued on connection teardown, including early rejections and cancellations. `ts` is the accept time in Unix seconds. The generated `request_id` matches the `X-LLMProxy-Request-ID` response header, independent of client or provider IDs. Times use monotonic milliseconds from accept. `ttft_ms` measures first parsed streaming text or tool name/arguments, not HTTP headers, keepalives or reasoning. It is null for buffered requests or if no output was observed. `duration_ms` includes downstream flushing.

`status` is the selected HTTP status; `upstream_status` is the upstream response status. Zero means unavailable. A 200 may still be `interrupted` after headers committed. Other outcomes include `completed`, `limited`, `cancelled`, `rejected`, `upstream_error`, `timeout`, `connect_error`, `dns_error`, `tls_error` and `transport_error`. `reason` is a fixed internal label for rejections and failed dispatches, such as `unauthorized`, `forbidden`, `no_route`, `quota`, `overloaded`, `payload_too_large`, `invalid_encoding`, `unsupported_expectation`, `malformed_request`, `invalid_model` or `invalid_stream`; it is null when unavailable. Null token counts, estimation flags or costs mean unavailable. The usage ledger, not this best-effort log, is the accounting source.

The gateway answers HTTP/1.1 `Expect: 100-continue` with an interim `100 Continue` response after headers, authentication and routing are accepted, then proceeds with the body. Other expectations on HTTP/1.1 are rejected with 417. HTTP/1.0 ignores `Expect`.

Only authenticated client names and configured provider and model labels are recorded. Arbitrary wildcard model IDs are omitted. Never use sensitive config labels. No prompts, response bodies, raw error text, URLs, credentials or incoming header values are copied. Treat log files as private. Owner-only directory and files are required. The active log rotates at 4 MiB and keeps four numbered backups (20 MiB total for gateway-written records). A private 2,048-record queue buffers writes. Overload or I/O failures increment the drop counter rather than blocking inference; graceful shutdown drains the queue. A crash can lose pending records.

## Dashboard

Open **Logs** after signing in. The authenticated `GET /api/usage/logs` tail reads the newest 2,000 lines or 1 MiB, whichever comes first, across rotation. Filters include UTC dates, client, provider, model, HTTP status, outcome and exact request ID. Pages show 50 records; the API returns one extra row when available. Refreshing can shift offsets. Summary cards, CSV and JSON exports remain usage-only. For older entries inspect the private numbered files locally.

## Verification

Run `DASHBOARD_BROWSER=1 zig build test -Doptimize=ReleaseSafe` (with Playwright available; see [dashboard docs](dashboard.md#qualification)) and `python3 bench/qualify.py --dashboard --access-log --waves 28` after a ReleaseSafe build. The benchmark uses local mock providers and checks rotation, cancellations, upstream errors, stream interruption, and usage reconciliation.
