# Usage dashboard (0.9.0)

Install libevent 2.1 alongside the gateway build dependencies. Build with `zig build -Doptimize=ReleaseSafe`. First [initialize the history schema](../migration/TOKEN_USAGE.md) in an existing private WAL ledger. Run the dashboard as a separate process, never as the inference service. It reads `usage_db` and optionally `admin_socket` from the gateway config without resolving provider credentials.

```sh
ENVLESS_ROOT=/path/to/private/envless-vault ~/.cargo/bin/envless exec --env=llmproxy-dashboard -- \
  zig-out/bin/llmproxy dashboard --config ~/.config/llmproxy/gateway.json --port 9072
```

Provision an independent random `LLMPROXY_DASHBOARD_TOKEN` (32–256 characters) through encrypted storage. Open http://127.0.0.1:9072/dashboard using the literal address. Add `--wireguard` only with a configured macOS WireGuard service. HTTP relies on loopback or the encrypted tunnel; never expose it through a public proxy. The static shell is public; data requires an eight-hour HttpOnly session cookie and per-session header held in tab storage. Sign out before leaving a shared browser. Sessions are scoped to the listener and lost on dashboard restart. No inference credentials are accepted as substitutes.

Dates are inclusive UTC; weeks start Monday. The overview compares equal-length prior intervals where available. Select a source to separate daily ExHub aggregates from native completions. The two logical Moark providers remain distinct. Costs sum known estimates only, not invoices. Check priced coverage before comparing. Requests shows native rows only (50 per page, sorting within page). System reads fixed `/admin/status`; Migration shows global changes and last successful check. Neither follows usage filters. Auto-refresh runs each minute in visible tabs.

Exports follow filters, not the selected table. JSON preserves original labels; CSV neutralizes formula prefixes. Narrow the interval if exceeding 4,000 groups or the browser export budget (50,000 rows / approximately 12 MiB). Treat downloaded files as private. The CLI supports larger exports.

The **Logs** tab requires [opt-in access logging](logging.md) on 0.9.2 or newer. It includes failed and cancelled requests, unlike the Requests tab.

## Qualification

`zig build test` includes isolated migration and HTTP tests. With Chrome and Playwright in the local AiderDesk checkout: `DASHBOARD_BROWSER=1 python3 tests/dashboard.py zig-out/bin/llmproxy`. Run `python3 bench/qualify.py` with and without `--dashboard` for synthetic same-ledger contention. Two runs per mode, baseline/load/load/baseline: 2,000/2,000 wave streams per mode, p95 completion 1,579–1,619 ms baseline vs 1,581–1,594 ms loaded. Loaded dashboard RSS 10 MiB; 399 queries across loaded runs. All four native ledgers reconciled at 1,484 rows each. This short local comparison does not establish parity on large datasets.
