# Phase 8J — 2026-12-24: not ready for generation traffic

Standalone ReleaseSafe build, not the launchd sidecar. No production routing changes.

## 8K follow-up — native SSE fixed (historical 8J results below)

Native streaming now requires the upstream protocol's terminal marker even without accounting, quotas or admin. Missing termination closes the chunked HTTP response without its final zero chunk (`IncompleteRead`), rather than injecting synthetic SSE data. Incomplete generations do not publish usage or reasoning. All four native protocols were tested with and without a ledger, including rejection of Chat's marker as a Messages terminator. All 47 tests passed in Debug, ReleaseSafe and local otpz runs; replay remained 306 routes and 106 fixtures without mismatches.

`python3 bench/qualify.py --waves 120` passed in 199.8 s overall. All 60,000 wave requests succeeded with 500 active upstream streams per wave. Worst wave p95: 159.13 ms first event, 1735.54 ms completion. RSS started at 17.8 MiB, peaked at 56.8 and settled at 33.8 after two idle seconds. Both abrupt disconnect and clean EOF missing [DONE] produced incomplete HTTP. Cancellation 32/32 (2.33 ms p95), recovery 24/24, drain 16/16; 60,484 expected ledger rows, zero estimates.

Direct Pi rerun: qwen3.6-flash tool round trip 2576 ms (2 rows), qwen3.8-flash Responses 1739 ms (1 row), hy4-flash Chat 1603 ms (0 rows, accounting check still failed). All returned the exact reply. No changes to billing, credential mapping, HY4 accounting or production.

## Reproduction (from llmproxy)

```sh
zig build -Doptimize=ReleaseSafe
# Requires the existing ExHub release; inspect export.exs first. Use a fresh private output directory.
python3 migration/import_exhub.py --exhub /path/to/exhub-checkout --out migration/generated-8j
python3 migration/verify.py migration/generated-8j
# Use a high file descriptor limit (tested with 10000).
python3 bench/qualify.py
```

Keep generated files private and ignored. Do not provision credentials into this candidate. Replay tests a temporary Unix listener, synthetic secrets and local HTTP destinations. It compares original destinations and proxy flags offline, not actual TLS, proxy connectivity or authorization. The benchmark intentionally returns nonzero on any failed gate.

## Import and differential checks

102 unique IDs, 7 aliases, 15 groups. 306/306 routes (Chat, Responses, Anthropic forwarding) matched destination, path, normalized model, selected custom headers and synthetic destination credentials for short inputs. Includes distinct routing of `minimax-m3.1-flash` and `MiniMax-M3.1-Flash`. All 106 synthetic Chat bodies matched as JSON, including four Qwen variants. Missing auth and unknown model rejected. Mock responses do not demonstrate provider response compatibility.

**16 unresolved Messages credential decisions** in review.json: OpenRouter (7), AMD (4), OrcaRouter (3) and RunInfra (1) resolve to GiteeAI; one GiteeAI resolves to MiniMax. Validate intent, destination ownership and scopes per route or disable it. Never forward source secrets across origins. These are included in replay, not cleared by it.

ExHub's content estimator differs from the gateway's approximate bytes/4. Matching token/request weights 1:200000 is not billing parity. Test both sides of that boundary before enabling pooled credentials. ExHub LangChain `/v1/messages`, local count_tokens, ASR, provider-specific wildcard routes and full redaction semantics are not covered. Keep these on ExHub. Process-local quotas, cache continuity and SQLite reconciliation need separate operational review.

## Direct Pi 1.5 → temporary gateway → Moark

Isolated Pi home and ephemeral client; ExHub supplied only the authorized test credential. One case per model, not a full cross-product.

| Model | Case | Exact reply | ms | SQLite |
|---|---|---|---:|---|
| qwen3.6-flash | Chat, 1 tool, 2 turns | yes | 2596 | 2 actual |
| qwen3.8-flash | Responses → Chat | yes | 1625 | 1 actual |
| hy4-flash | Chat | yes | 1537; repeat 1779 | failed; repeat 0 rows instead of 1 |

HY4 remains blocked. Inspect sanitized terminal-event and usage metadata and shutdown timing before attributing this to any particular cause. Do not infer a zero-cost completion.

## Standalone loopback observations

One run, private Unix client, Python asyncio mock, 640 provider slots (default 128), two synthetic keys to allow recovery during 429 cooldown, SQLite enabled. First event and completion p95 are milliseconds. Not a comparison with Elixir or a production capacity guarantee.

| Workload | Passed | req/s | first p95 | end p95 |
|---|---:|---:|---:|---:|
| Sequential | 100/100 | 2625.6 | 0.37 | 0.37 |
| 16 streams | 64/64 | 132.0 | 5.56 | 123.49 |
| 64 streams | 256/256 | 482.6 | 13.78 | 140.81 |
| 500 active, wave 1 | 500/500 | 313.1 | 73.29 | 1588.04 |
| 500 active, wave 2 | 500/500 | 311.4 | 70.03 | 1596.55 |
| ~4 MiB | 8/8 | 41.4 | 5.76 | 192.90 |
| ~4 MiB at 2 MiB/s | 16/16 | 7.9 | 5.70 | 2015.13 |

Gateway RSS sampled every ~100 ms: 17.9 MiB initially, 52.1 peak, 38.2 after two idle seconds. Both waves reached 500 upstream requests simultaneously, each held ~1.5 s; not a long soak. 32/32 upstream disconnects within one second (p95 8.39 ms). 429 and 503 propagated once each; 24/24 recovery and 16/16 in-flight drain passed. SQLite: 1484 successes, 2968 input and 1484 output tokens, zero estimates. No failed/cancelled rows expected.

**Failed gate:** abrupt upstream truncation broke downstream HTTP framing as expected, but a clean native Chat SSE EOF without `[DONE]` yielded a normal HTTP terminator with no error event. `src/io.c` only promotes exchange finalization failure to transport failure during conversion. Distinguish missing required protocol completion from accounting-only failures before changing passthrough. Require explicit interruption signaling, no successful accounting/cache publication and a passing rerun.

Debug, ReleaseSafe and local otpz test runs passed (46 each), including control-plane reload and breaker checks. Zig formatting, Ruff and Draft 2020-12 validation of merged examples and candidate passed. These checks do not override the two failed gates or pending credential reviews. See [rollback and staged rollout](ROLLBACK.md).
