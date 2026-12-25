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

Use `--port` to choose an unused temporary loopback port (default 9071). Pi runs
in an isolated temporary home with its own settings directory, using its OpenAI
provider override with the client token in its environment. No bridge, MCP,
session storage, or user config changes. `--tool` opts into a single
fixed-output local extension to test a multi-turn tool call.

Inject a funded provider API key into the test process using your secret manager
of choice (here via [`envless`](https://github.com/biliboss/envless), or export
`GITEE_AI_TEST_TOKEN` yourself):

```sh
# Direct upstream: requires a funded test key in GITEE_AI_TEST_TOKEN (override with --key-env).
export ENVLESS_ROOT=/path/to/private/envless-vault
envless exec --env=dev -- python3 tests/pi_smoke.py zig-out/bin/llmproxy --direct --port 19071
# Override the direct origin/model if needed:
# envless exec -- python3 tests/pi_smoke.py zig-out/bin/llmproxy --direct --base-url https://provider.example.com/v1 --key-env MY_PROVIDER_KEY
# Separate compatibility test; requires a trusted ExHub on loopback:9069.
python3 tests/pi_smoke.py zig-out/bin/llmproxy --pooled --tool --port 19071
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
another shell. SIGINT/SIGTERM stops the service. Use a dedicated `0700` owner-only
parent (enforced by the binary), an absolute socket path, and a trusted mock origin
without a path. There is **no client authentication** in this mode and client
`Authorization` headers are forwarded to the configured origin: anyone who can
reach the socket can use the upstream. No PII scrubbing or accounting runs here.
Do not use it for real prompts or provider keys; prefer `serve --config` instead.

## Transport contract

* One origin per process. HTTPS explicitly enables libcurl peer certificate and
  hostname verification (`SSL_VERIFYPEER`/`SSL_VERIFYHOST`), with self-signed CA
  coverage in `tests/integrations.py`. Cleartext upstream HTTP is limited to
  `127.0.0.1`. For upstreams signed by a private CA, set `LLMPROXY_CA_BUNDLE` to an
  absolute PEM CA bundle path (`CURLOPT_CAINFO`); never point it at an untrusted
  bundle. No redirects or ambient proxy. No external downloads required.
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

## Optional ExHub migration and benchmarks (external checkout required)

Standalone `llmproxy` does not require ExHub (an external Elixir/Erlang LLM gateway)
or Erlang/Elixir. If you operate an ExHub installation and want to migrate routes
or compare transport behavior, the optional tools in `migration/` and
`bench.py`/`bench.exs` work against a **local ExHub checkout and release build**
that you supply:

- [Offline route migration](migration/ROLLOUT.md), [qualification gates](migration/QUALIFICATION.md),
  and [rollback boundaries](migration/ROLLBACK.md). Exports and generated candidates
  stay in private `0700` directories (gitignored) and are verified offline against
  local mocks (`python3 migration/verify.py PRIVATE_EXPORT_DIR`).
- [ExHub daily usage import](migration/TOKEN_USAGE.md) for the usage ledger and dashboard.
- `python3 bench.py` (run from an ExHub checkout with development Erlang/Elixir on
  `PATH`) measures ExHub's `Exhub.ProxyClient` against a local HTTP mock via
  `bench.exs`. It is not part of `zig build test` and never contacts an external service.
- `python3 probe.py zig-out/bin/llmproxy` is an **opt-in external network** check of
  three public `/v1/models` endpoints (OpenAI, Anthropic, Moark) without credentials;
  never run it in offline CI expecting zero external connections.

## Optional WireGuard access (macOS)

To add a private IPv4 /24 listener alongside loopback, set `server` as below.
Replace the placeholder UUID with the WireGuard.app service from `scutil --nc list`
and use the local tunnel address. Restart the standalone gateway after changes.

```json
{"http_port":9071,"wireguard":{"service_id":"11111111-2222-4333-8444-555555555555","address":"10.23.0.21"}}
```

Here `service_id` is a placeholder UUID for illustration — replace it with your
actual WireGuard service UUID from `scutil --nc list`. `address` must be a
private IPv4 host address (`10.0.0.0/8`, `172.16.0.0/12`, or `192.168.0.0/16`)
other than `.0` or `.255` on the local tunnel interface.

A missing or mismatched tunnel leaves the local API available. The gateway
retries automatically. Only hosts within the same /24 can use this listener.
Verify peer routes through WireGuard before sending a gateway bearer token:
HTTP itself is not TLS. Never distribute provider credentials. Administration
and metrics stay on the private Unix socket. Remove `wireguard` and restart
to disable tunnel access.

## Security and license

See [SECURITY.md](SECURITY.md) for private vulnerability reporting and deployment security boundaries. Licensed under the [MIT License](LICENSE).
