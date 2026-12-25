# Migration qualification gates

This document describes the checks and known limits to review before migrating real traffic to llmproxy. For commands to generate and replay a candidate offline, see [ROLLOUT.md](ROLLOUT.md).

## Automated local gates

Run with a ReleaseSafe build and local mock fixtures only:

```sh
zig build test
zig build test -Doptimize=ReleaseSafe
python3 tests/protocols.py zig-out/bin/llmproxy
python3 tests/gateway.py zig-out/bin/llmproxy
python3 tests/pipeline.py zig-out/bin/llmproxy
python3 tests/control.py zig-out/bin/llmproxy
python3 tests/dashboard.py zig-out/bin/llmproxy
python3 bench/qualify.py   # local mock load test; uses ephemeral ports
```

If you exported a private route snapshot (see [ROLLOUT.md](ROLLOUT.md)), replay it against local mocks — never against live providers:

```sh
python3 migration/verify.py /path/to/private/export-dir
```

`bench/qualify.py` requires ample file descriptors (`ulimit -n 10000` for high-concurrency wave runs) and an idle host. `--waves 120` runs 60,000 wave requests at the default concurrency, plus the other cases, and takes several minutes.

For a macOS high-concurrency build, use `zig build -Doptimize=ReleaseSafe -Dcurl-prefix="$(brew --prefix curl)"` and verify the linked library with `otool -L zig-out/bin/llmproxy`. Raising the descriptor limit alone cannot fix a select-based libcurl. Run `python3 bench/qualify.py --embedded-dashboard --access-log --waves 120` to exercise a single process. Use `--dashboard` instead for a separate dashboard process, or omit both to isolate transport. `--concurrency N` sets the wave size (1–640). No failed stream is retried.

Require four worker starts, zero unexpected exits, zero curl poll/perform errors, no descriptor rejections or dropped logs, the requested peak concurrency, and exact ledger reconciliation. For high concurrency require `llmproxy_curl_fd_limited 0`. Compare RSS checkpoints and post-load RSS separately: a successful ledger does not establish a memory plateau.

## Native streaming and termination

Native streaming requires the upstream protocol's terminal marker (such as `[DONE]` for OpenAI Chat SSE) even when no usage ledger or accounting is configured. A clean TCP/HTTP EOF before that marker is treated as an incomplete stream: the gateway closes chunked HTTP without its final zero chunk so clients observe `IncompleteRead` rather than a clean completion, and does not publish usage or reasoning cache entries for interrupted generations. All four native protocols are covered by tests both with and without a ledger.

## Known migration limits

Review these limits against your source gateway's behavior:

1. **Cross-provider credential references.** Exports can contain routes whose resolved target origin differs from where their original credentials were intended to be used. `import_exhub.py` records these in `review.json`. Never forward a source credential to a destination you have not explicitly reviewed and scoped for it.
2. **Billing and token estimation.** llmproxy's local token estimator approximates tokens from text bytes. Matching a previous gateway's token/request billing ratio requires validating both sides of weight boundaries in your own configuration; do not assume billing parity without reconciliation.
3. **Scope of compatibility.** Endpoint parity depends on protocol and model. Provider-specific endpoints (audio/transcription, nonstandard `/v1/messages` extensions, vendor-specific thinking blocks, full upstream error bodies) may not match another gateway's conversion or redaction rules. Test tool calls, streaming, multimodal inputs, and token counting for each client model before switching.
4. **Process-local state.** Rate-limit counters, concurrency admission, reasoning caches, and credential cooldowns are process-local. They do not carry over to a new instance during a cutover.
5. **Smoke tests requiring real upstreams are opt-in.** `probe.py` and `tests/pi_smoke.py` contact external origins or use paid credentials and are excluded from `zig build test`.

Offline replay verifies routing, header filtering, authentication checks, and SSE handling against mocks. It does not prove upstream model availability, credential entitlements, or production capacity.
