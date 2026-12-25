# llmproxy — standalone Zig + otpz LLM gateway

[User guide and quickstart](GUIDE.md) · [Emacs and AiderDesk](integrations/README.md) · [Agent instructions](AGENTS.md) · [Design](DESIGN.md)

[Access logging](docs/logging.md) · [Usage dashboard](docs/dashboard.md) · [Historical migration](migration/TOKEN_USAGE.md)

Requires Zig 0.17, libevent, libcurl, SQLite 3 (JSON support), pthreads, pkg-config and PCRE2 (libpcre2-8). Python 3 for tests. The default
build uses a pinned otpz revision and content hash in `build.zig.zon`; use
`zig build -Dotpz=../otpz` to build against a local sibling instead. Tested on macOS.

```sh
zig build
zig build test
zig build test -Doptimize=ReleaseSafe
```

## Standalone gateway (8A–8I)

Try the CLI without network access or credentials:

```sh
zig-out/bin/llmproxy config validate --config config/example.json
zig-out/bin/llmproxy providers list --config config/example.json
zig-out/bin/llmproxy models resolve qwen3--no-think+effort-medium --config config/example.json
zig-out/bin/llmproxy routes explain --config config/example.json --model fast --client editor --tokens 100000
```

Copy `config/example.json` and `config/providers.json` to a trusted private
configuration directory, copy `config/exhub-transforms.json`, choose an unused loopback port or
an absolute socket under an existing 0700 parent and set the provider URLs, models and actual billing weights. Inject
only the referenced variables using your secret manager. Do not put values
in JSON or command arguments. Validate with the same environment used to serve:

```sh
zig-out/bin/llmproxy config check --config ~/.config/llmproxy/example.json
zig-out/bin/llmproxy serve --config ~/.config/llmproxy/example.json
```

Clients use `http://127.0.0.1:9071/v1` (example) or a Unix socket with a gateway client token. The initial
service supports native Chat Completions, Responses, Anthropic Messages and
a local model list. It is **not** a complete replacement for ExHub policy;
text redaction is on by default; usage persistence and protocol conversion are opt-in. See [DESIGN.md](DESIGN.md) for the
contract, [schema](config/schema.json), [next steps](ROADMAP.md), and
`tests/gateway.py` for an isolated end-to-end example with ephemeral credentials.

## Protocol conversion and usage

Keep `convert` omitted unless you want cross-protocol routing. To expose an
OpenAI Chat provider to other clients, set `"convert": true` on that provider
and permit the desired client endpoint in its routes. `"protocol": "responses"`
uses a Responses upstream; `"gemini"` uses a `/v1beta` base. Native `openai`
without conversion still forwards Responses natively. See DESIGN.md for limits.

To persist completed usage, add an absolute `usage_db` path to the root JSON
in a private, existing 0700 directory. Optionally add `pricing` to each provider
with numeric `input_per_million` and `output_per_million` USD rates. Set both
rates to match your contract. Without pricing, costs are unknown, not zero.

```sh
zig-out/bin/llmproxy usage stats --config ~/.config/llmproxy/example.json
```

The CLI emits one JSON row per client/provider/model. `tests/protocols.py`
exercises 32 combinations (4 APIs × 4 upstream formats × streamed/buffered),
fragmented tool arguments, reasoning, interruption, estimates and cost totals.

## Operations (8H–8I)

`config/operations.json` is a local two-provider example, not production pricing.
It needs a private directory, the referenced injected variables and two trusted
local mock origins. Do not point real credentials at untrusted processes.

```sh
zig-out/bin/llmproxy config validate --config config/operations.json
# For a running instance configured with this private admin socket:
admin=/tmp/llmproxy-private/admin.sock
curl --unix-socket "$admin" http://localhost/admin/status
curl --unix-socket "$admin" http://localhost/metrics
curl --unix-socket "$admin" -X POST http://localhost/admin/config/validate
curl --unix-socket "$admin" -X POST http://localhost/admin/config/reload
```

The management socket is disabled by default. No public admin listener. Use a
dedicated 0700 directory. `SIGHUP` reloads configuration; `SIGTERM` requests
bounded draining. See DESIGN.md for admission semantics, limits and restrictions.

## Optional Pi integration (real generation; not part of `zig build test`)

Port 9070 is occupied by ExHub on the development machine. Use `--port` to
change the temporary loopback port from 9071. Pi runs in an isolated temporary
home, using its OpenAI provider override with the client token in its environment.
No bridge, MCP, user tools, session storage, or user config changes. `--tool`
opts into a single fixed-output local extension to test a multi-turn tool call.

```sh
# Direct Moark: requires a funded test key injected into this process.
ENVLESS_ROOT=/path/to/private/envless-vault envless exec -- python3 tests/pi_smoke.py zig-out/bin/llmproxy --direct
# Separate compatibility test; requires a trusted ExHub on loopback:9069.
python3 tests/pi_smoke.py zig-out/bin/llmproxy --pooled --tool
```

Add `--responses` to test Pi Responses → Chat conversion. Successful smoke runs
check an ephemeral SQLite database for exactly one row per model turn.
A quota error is not automatically retried with another credential. The pooled
path uses ExHub's model routing and is not evidence of direct generation success.

## Legacy fixed-origin sidecar (no arguments)

Tests run a temporary loopback HTTP mock and private Unix socket. For a manual
mock run, supply the port of your own loopback server:

```sh
sockdir=$(mktemp -d /tmp/llmproxy.XXXXXXXX)
echo "$sockdir/proxy.sock"
LLM_SOCKET="$sockdir/proxy.sock" LLM_ORIGIN=http://127.0.0.1:8080 zig-out/bin/llmproxy
```

Use `curl --unix-socket /path/to/proxy.sock http://local/v1/models` in
another shell. SIGINT/SIGTERM stops the service. Use a dedicated 0700
parent, absolute socket path, and trusted mock origin without a path. No
application authentication: access to this socket grants upstream access.
No vault, PII scrubbing or accounting here. Do not send real prompts or keys.

## Transport contract

* One origin per process. HTTPS uses libcurl default certificate and hostname
  checks; cleartext is limited to IPv4 loopback. No redirects or ambient proxy.
  TLS has not been integration-tested. No external downloads required.
* `src/main.zig`: otpz one_for_one supervisor, four gen_server workers owning
  pthread handles, periodic health checks. Native crashes affect the process.
* `src/io.c`: four otpz-supervised libcurl multi loops, each up to 192 active
  Unix sockets and 64 MiB of reserved request bodies. Excess body reservations
  get 503; a full loop stops accepting. Kernel backlog requested: 1024.
  HTTP/1.1 upstream, 8s connect, 120s low-speed, 600s total. Per-stream
  output capped at 64 KiB; pause before framing a chunk that cannot fit and
  resume after draining. Five-second local read/write inactivity deadline.
  The fixed-origin sidecar drains for up to one second before cancellation.
* `src/transport.zig`: one HTTP request per socket, GET/POST `/v1/` prefix,
  16 KiB headers, 8 MiB buffered body, Content-Length only. Explicit header
  allowlists. No multipart-specific handling, Expect, request compression or
  pipelining. Upstream status and selected headers pass through. Responses
  are re-chunked as received; a stalled client pauses its transfer. No
  full-response collection. A truncated response never gets a final chunk.

## ExHub migration contract (not yet implemented)

Keep routing, provider secrets and policy in ExHub. Pass final authorized,
redacted bytes only. Never accept an upstream URL from a downstream request.

| Existing path | Required parity before switching |
| --- | --- |
| `router.ex` OpenAI GET/POST wildcard | Preserve resolved target, path/query, provider auth pool, aliases, model variants, reasoning effort, tool messages and provider overrides. Keep audio separate. |
| `/v1/responses` | Fixed upstream path; no temperature insertion. |
| Anthropic wildcard and `/v1/messages` | Preserve auth/version, conversions and event semantics. Do not reroute local token counting. |
| Groq, Google, Cohere, Samba, BailianCloud | Explicit per-provider paths, headers, model-specific transforms, proxy policy and TLS compatibility. Not covered by the single-origin prototype. |
| `proxy_plug.ex` | Preserve redaction and opt-out policy; replace full-stream collection only after incremental usage, estimate fallback and reasoning cache tests. |
| `proxy_client.ex` | Preserve cancellation and pool isolation. Add tests for TLS, outbound HTTPS proxy, overload, slow clients, errors and restart before cutover. |

No automatic replay of requests. A future backend switch should affect new
requests only and default to Elixir. Require equivalent end-to-end workloads
before claiming any performance gain.

## Existing baseline

From ExHub root with development Erlang first on PATH:

```sh
python3 /path/to/llmproxy/bench.py
MIX_ENV=test mix test --no-start test/exhub/proxy*_test.exs test/exhub/router/
```

`bench.py` uses a local HTTP mock. 10 warmups then 100 sequential 64 KiB GETs
through `Exhub.ProxyClient.request_stream/1` to full consumption: p50 224 µs,
p95 302 µs in one local run. Excludes router, usage tracking and downstream
writes. Not comparable to Unix socket round trips. Existing suite: 9 doctests,
149 tests, one failure at `test/exhub/router/config_test.exs:343` (pool selection).
## Phase 4: shared response semantics

`Exhub.HTTP.ResponseObserver` runs in ExHub, not in the transport. This keeps
usage and private reasoning inside the existing trust boundary, without a
second copy of provider rules in Zig. Both backends must produce the same
status/header/chunk/error events. The observer supports OpenAI Chat and
Responses, Anthropic message updates and Google usageMetadata. It limits
one JSON document or SSE event to 1 MiB, and Kimi/MiMo reasoning to a
separate 1 MiB budget; overflow can lose cache entries and cause estimated
counts. Missing output uses a byte-based approximation. Only successful,
fully enumerated streams publish. Zig contract tests cover forwarding the
resolved Chat, Responses and Anthropic Messages requests to a mock. No
live providers or ExHub-to-Zig routing are enabled by this phase.
## Phase 7A qualification

Active stream regions are anonymous mappings released at disconnect. Each
multi loop limits cached connections to 16, independent of active admission.
`python3 probe.py zig-out/bin/llmproxy` is **opt-in external network** access:
it checks three public model-list endpoints without credentials or prompts.
The ExHub `EXHUB_TEST_LLMPROXY` suite tests an untrusted TLS peer locally.
ExHub's `:canary` mode is limited to sampled model-list GETs; see its
`docs/modules/llm-proxy.md`. Do not route live requests by default.

## ExHub migration

[ExHub migration qualification](migration/QUALIFICATION.md) and [rollback plan](migration/ROLLBACK.md). The generated candidate is for offline review, not deployment.

## Optional WireGuard access (macOS)

To add a private IPv4 /24 listener alongside loopback, set `server` as below.
Replace the placeholder UUID with the WireGuard.app service from `scutil --nc list`
and use the local tunnel address. Restart the standalone gateway after changes.

```json
{"http_port":9071,"wireguard":{"service_id":"00000000-0000-0000-0000-000000000000","address":"10.23.0.21"}}
```

A missing or mismatched tunnel leaves the local API available. The gateway
retries automatically. Only hosts within the same /24 can use this listener.
Verify peer routes through WireGuard before sending a gateway bearer token:
HTTP itself is not TLS. Never distribute provider credentials. Administration
and metrics stay on the private Unix socket. Remove `wireguard` and restart
to disable tunnel access.
