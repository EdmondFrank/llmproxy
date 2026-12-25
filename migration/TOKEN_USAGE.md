# Importing ExHub daily usage

Keep ExHub running and the original NDJSON intact. Use an owner-private backup directory (`umask 077`). Back up the live WAL ledger using SQLite's online backup API, **not** a copy of the main file. Copy the NDJSON from one open descriptor into a private snapshot. Check counts and totals independently before import. The initial snapshot must be complete: no importer can infer missing rows without a baseline.

```sh
bin=zig-out/bin/llmproxy
cfg=$HOME/.config/llmproxy/gateway.json
snapshot=${SNAPSHOT:?set SNAPSHOT to a private immutable copy}
"$bin" usage import-exhub --config "$cfg" --source "$snapshot" --dry-run
"$bin" usage import-exhub --config "$cfg" --source "$snapshot"
"$bin" usage verify --config "$cfg" --source "$snapshot"
"$bin" usage import-exhub --config "$cfg" --source "$snapshot" # unchanged
```

Dry-run validates input, not compatibility with previous imports. Import stages a full snapshot (64 MiB max), then atomically adds `usage_history`, `usage_imports`, `usage_check`, the `usage_daily` view and a time index. The eight-column native `usage` table remains unchanged. Verify compares all historical fields. Check `PRAGMA integrity_check`, original native row retention and source sums. Historical request counts are cumulative per model/day; `last_seen` is the most recent update, not an event timeline. Client and token-estimation status are unknown. Combined totals may overlap where both systems tracked a request.

Schedule `usage import-exhub` against the live, atomically replaced file every 300 seconds as a single job without secrets. Unchanged snapshots update only the check timestamp; changed imports are audited. Missing or remapped identities, decreasing counts or cost, invalid dates and malformed input fail closed. Check scheduler exit status if the check timestamp stalls. Do not bypass failures by deleting history.

To remove imported rows, first unload the sync job, then run `"$bin" usage rollback-exhub --config "$cfg"`. This records rollback, preserves native traffic and leaves schema in place. Re-import a verified snapshot before resuming sync. Never overwrite a live ledger with an older backup. For private offline analysis use `usage export --config "$cfg" --format json` or `csv` with a protected output destination. See [dashboard](../docs/dashboard.md).
