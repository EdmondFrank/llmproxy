# llmproxy

A local-first, authenticated LLM gateway written in Zig. llmproxy gives clients a single OpenAI-, Anthropic-, and Gemini-compatible endpoint in front of one or more upstream model providers, with per-client access control, credential pools, optional protocol conversion, PII text redaction, usage accounting, and a private management socket.

llmproxy runs on loopback or a private tunnel by default. It is designed for a workstation, a personal server, or a small trusted fleet—not as an unauthenticated public edge proxy.

## Features

- **Multiple API formats:** Native OpenAI Chat Completions, OpenAI Responses, Anthropic Messages, and Gemini `generateContent` / `streamGenerateContent` endpoints, plus opt-in cross-protocol text and tool-call conversion.
- **Routing and credentials:** Model aliases and variant modifiers, per-client model and endpoint permissions, ordered routes, credential pools (`priority`, `round_robin`, `minimum_cost`), passive circuit breakers, and credential cooldowns.
- **Request policy:** Configurable request transforms and heuristic PII text redaction (enabled by default, with no client opt-out), plus client/provider/model-namespaced Chat reasoning restoration.
- **Operations:** Process-local request, token, and daily budget admission; validated atomic configuration reload (`SIGHUP` or admin socket); bounded connection draining; and a `0600` Unix management socket.
- **Observability:** Optional SQLite usage ledger with JSON output, opt-in metadata access logs, Prometheus metrics, and an authenticated usage dashboard (embedded or standalone).
- **Private access and integrations:** Optional macOS WireGuard `/24` listener, Emacs (`gptel`) and AiderDesk client adapters, and offline migration tooling for existing ExHub deployments.

## Documentation

| Topic | Document |
| --- | --- |
| Client setup and running a gateway | [User guide](GUIDE.md) |
| Architecture, routing, protocols, and limits | [Design](DESIGN.md) |
| Configuration fields and validation rules | [JSON schema](config/schema.json) |
| Deployment boundaries and vulnerability reporting | [Security policy](SECURITY.md) |
| Shipped capabilities and planned work | [Roadmap](ROADMAP.md) |
| Development setup and pull request guidelines | [Contributing](CONTRIBUTING.md) |
| Emacs and AiderDesk adapters | [Client integrations](integrations/README.md) |
| Access logs and usage dashboard | [Access logging](docs/logging.md), [Usage dashboard](docs/dashboard.md) |
| Migrating routes or usage from ExHub | [Offline rollout](migration/ROLLOUT.md), [Qualification](migration/QUALIFICATION.md), [Rollback](migration/ROLLBACK.md), [Usage import](migration/TOKEN_USAGE.md) |

## Requirements

- **Zig 0.17.0** and a C compiler with libc and pthreads.
- **System libraries:** libcurl, SQLite 3 (with JSON support), PCRE2 (`libpcre2-8`), and libevent 2.1, discoverable via `pkg-config`.
- **Python 3** (3.11+ recommended) for tests. Optional Node.js tests cover the dashboard UI and TypeScript client adapter and are skipped when Node is unavailable.

The default build fetches a pinned `otpz` revision and verifies its content hash via `build.zig.zon`. To build against a local sibling checkout for compatibility testing, pass `-Dotpz=../otpz` (the release dependency pin is not changed). See [otpz application qualification](docs/otpz-qualification.md).

llmproxy is tested on macOS. Non-macOS platforms are not yet fully qualified (see the [roadmap](ROADMAP.md)), and the optional WireGuard listener integration is macOS-only.

On macOS, install the library dependencies with Homebrew (install Zig 0.17.0 from [ziglang.org](https://ziglang.org/download/) or your version manager):

```sh
brew install pcre2 libevent sqlite curl pkg-config
```

## Build and test

From the repository root:

```sh
# macOS: select the Homebrew curl installed above for high concurrency.
zig build -Doptimize=ReleaseSafe -Dcurl-prefix="$(brew --prefix curl)"
# Other platforms with poll-capable system libcurl:
# zig build -Doptimize=ReleaseSafe
zig build test
zig build test -Doptimize=ReleaseSafe -Dcurl-prefix="$(brew --prefix curl)"
```

`-Dcurl-prefix` selects an installed libcurl and its headers. On non-Homebrew systems omit it or use the appropriate prefix. Keep that library installed while running the binary. Check `llmproxy_curl_fd_limited` on the private `/metrics` endpoint: `1` means high descriptors were unavailable or unsupported, even if the shell's file limit is high. See [load qualification](migration/QUALIFICATION.md) before handling hundreds of streams.

The binary is written to `zig-out/bin/llmproxy`. `zig build test` runs the local integration suites against temporary loopback mocks and synthetic credentials; it does not make external network requests.

## Try the offline CLI

You can explore configuration validation and routing without network access or credentials:

```sh
zig build
zig-out/bin/llmproxy config validate --config config/example.json
zig-out/bin/llmproxy providers list --config config/example.json
zig-out/bin/llmproxy models resolve qwen3--no-think+effort-medium --config config/example.json
zig-out/bin/llmproxy routes explain --config config/example.json --model fast --client editor --endpoint chat --tokens 100000
```

`routes explain` evaluates static configuration and the supplied token estimate. It does not check live provider health or send a prompt.

## Run your first gateway

For a complete walkthrough—including a minimal single-provider configuration and client `curl` helpers—see [Build and run](GUIDE.md#build-and-run) in the user guide. The short version:

1. Create a private configuration directory (`0700`) and copy `config/example.json` together with its included files (`config/providers.json` and `config/exhub-transforms.json`) into it, keeping their relative filenames.
2. Set your provider base URLs, model patterns, billing weights, and client model permissions. Choose an unused loopback port or an absolute Unix socket path inside an existing `0700` directory.
3. Keep credentials out of JSON. Configuration uses `env:NAME` references (`LLM_CLIENT_TOKEN`, `GITEEAI_TOKEN_API_KEY`, and `GITEEAI_REQUEST_API_KEY` in `config/example.json`); inject the values through your secret manager into the gateway process environment only.
4. Validate and start:

   ```sh
   zig-out/bin/llmproxy config check --config ~/.config/llmproxy/example.json
   zig-out/bin/llmproxy serve --config ~/.config/llmproxy/example.json
   ```

Clients connect to `http://127.0.0.1:9071/v1` (or your configured Unix socket) and authenticate with a **gateway client token**, never a provider API key. `config validate` checks structure and semantics offline without secrets; `config check` also resolves `env:` references.

### Protocol conversion and usage accounting

Native routing is the default. To expose a Chat Completions provider to Responses or Anthropic clients, set `"convert": true` on that provider and allow the desired client endpoint in its routes. Setting `"protocol": "responses"` selects a Responses upstream, and `"gemini"` selects a `/v1beta` Gemini base. Conversion covers common text and function-call flows, not lossless SDK parity—see [Protocol conversion and boundaries](DESIGN.md#protocol-conversion-and-boundaries).

To persist completed usage, set an absolute `usage_db` path in the root JSON (inside an existing private `0700` directory) and optionally configure per-provider `pricing` rates (`input_per_million` and `output_per_million` in USD). Without pricing, cost is recorded as unknown, not zero:

```sh
zig-out/bin/llmproxy usage stats --config ~/.config/llmproxy/example.json
```

The command emits one JSON row per client/provider/model tuple. For an embedded or standalone authenticated web dashboard over the ledger, see [docs/dashboard.md](docs/dashboard.md).

## Operations and administration

`config/operations.json` is a two-provider local example illustrating quotas, balancing, persistence, and administration (its weights and rates are illustrative, not production prices). Run it only with private directories, injected environment variables, and trusted origins.

Management is disabled by default and listens only on a private `0600` Unix socket (`admin_socket`), never on TCP. Place the socket inside a dedicated, pre-existing `0700` directory:

```sh
zig-out/bin/llmproxy config validate --config config/operations.json

# With admin_socket set to /tmp/llmproxy-private/admin.sock:
admin=/tmp/llmproxy-private/admin.sock
curl -q --unix-socket "$admin" http://localhost/admin/status
curl -q --unix-socket "$admin" http://localhost/metrics
curl -q --unix-socket "$admin" -X POST http://localhost/admin/config/validate
curl -q --unix-socket "$admin" -X POST http://localhost/admin/config/reload
```

Use atomic file replacement when editing candidate config files. `SIGHUP` is equivalent to `/admin/config/reload`; invalid candidates are rejected without disturbing active requests. `SIGINT` or `SIGTERM` initiates a bounded drain (`drain_timeout_ms`, default 10 seconds); a second signal forces cancellation. Listener, database path, upstream URL/protocol, or client/provider identity changes require a staged process replacement rather than hot reload. See [Management and lifecycle](DESIGN.md#management-and-lifecycle) for details.

## Optional WireGuard access (macOS)

To add a private IPv4 `/24` listener alongside loopback, configure `server.wireguard` and restart the gateway (listener changes are not hot-reloaded):

```json
{"http_port": 9071, "wireguard": {"service_id": "00000000-0000-0000-0000-000000000000", "address": "10.23.0.21"}}
```

- `service_id` is the WireGuard.app service UUID from `scutil --nc list` (`00000000-0000-0000-0000-000000000000` above is a placeholder—replace it with your real UUID).
- `address` must be a private IPv4 host address (`10.0.0.0/8`, `172.16.0.0/12`, or `192.168.0.0/16`) other than `.0` or `.255` assigned to that local tunnel interface.

The listener verifies the VPN service identity, WireGuard subtype, interface, address, and `/24` mask, and admits only peers within that `/24`. If the tunnel is missing or mismatched, new WireGuard admissions stop while loopback remains available; the gateway keeps retrying. Verify peer routes through WireGuard before sending traffic—HTTP inside the tunnel is still cleartext HTTP, relying on the encrypted WireGuard transport. Never distribute provider credentials to clients. Administration and metrics remain on the private Unix socket. Remove `wireguard` and restart to disable tunnel access.

## Client integrations

Opt-in Emacs (`gptel`) and AiderDesk adapters in [`integrations/`](integrations/README.md) connect directly to llmproxy and inject a scoped gateway client token into a child `curl` process via a secret manager, so editor processes never hold provider keys. See [integrations/README.md](integrations/README.md) for setup and environment variables.

## Optional live smoke tests and network probes

These checks are **not** part of `zig build test` and are never run in CI:

- **Pi generation smoke test (`tests/pi_smoke.py`):** Performs real, potentially billable provider generations. It runs Pi in an isolated temporary home with its own settings directory and an ephemeral loopback port (`--port`), using its OpenAI provider override with the gateway client token in the environment. It does not modify user configuration, sessions, or global tools. Pass `--tool` to exercise one fixed-output local extension for a multi-turn tool call, and `--responses` to test Responses-to-Chat conversion.

  Inject a funded provider API key into the test process with your secret manager (for example [`envless`](https://github.com/biliboss/envless), or set the variable in your environment directly):

  ```sh
  # Direct upstream generation: requires GITEE_AI_TEST_TOKEN (override with --key-env).
  export ENVLESS_ROOT=/path/to/private/envless-vault
  envless exec --env=dev -- python3 tests/pi_smoke.py zig-out/bin/llmproxy --direct --port 19071

  # Override the direct origin or key variable:
  # envless exec -- python3 tests/pi_smoke.py zig-out/bin/llmproxy --direct \
  #   --base-url https://provider.example.com/v1 --key-env MY_PROVIDER_KEY

  # Separate compatibility test: requires a trusted local ExHub on loopback:9069.
  python3 tests/pi_smoke.py zig-out/bin/llmproxy --pooled --tool --port 19071
  ```

  A successful run verifies exactly one row per model turn in an ephemeral SQLite database. A quota error is not automatically retried with another credential. The `--pooled` path uses ExHub's model routing and is not evidence that direct upstream generation works.
- **External catalog probe (`probe.py`):** `python3 probe.py zig-out/bin/llmproxy` makes **real outbound network requests** to three public unauthenticated `/v1/models` endpoints (OpenAI, Anthropic, and Moark) to check transport behavior. Never run it in offline CI expecting zero external connections.
- **Local load qualification (`bench/qualify.py`):** Run against a ReleaseSafe build on an idle machine with ample file descriptors (`ulimit -n`). It targets local mocks only—never point benchmarks at an external or production service. `--waves 120` is a long, resource-intensive run. See [migration/QUALIFICATION.md](migration/QUALIFICATION.md).

## Legacy fixed-origin sidecar (no arguments)

Running `llmproxy` with no arguments starts a legacy compatibility transport (`LLM_SOCKET` and `LLM_ORIGIN`) retained for existing ExHub deployments. It is **not** the authenticated gateway:

- There is **no client authentication**, no PII redaction, and no usage accounting.
- Client `Authorization` headers are forwarded to `LLM_ORIGIN`.
- Anyone who can reach the socket can use the configured upstream.

Use it only with a private `0700` socket directory, an absolute socket path, and a trusted origin (a local mock in development). Do not use it for real prompts or provider keys—prefer `serve --config` instead.

For a manual local mock run (replace port `8080` with your own loopback mock server):

```sh
sockdir=$(mktemp -d /tmp/llmproxy.XXXXXXXX)
chmod 700 "$sockdir"
echo "$sockdir/proxy.sock"
LLM_SOCKET="$sockdir/proxy.sock" LLM_ORIGIN=http://127.0.0.1:8080 zig-out/bin/llmproxy
```

In another shell, run `curl --unix-socket "$sockdir/proxy.sock" http://local/v1/models` (using the socket path printed above). Press Ctrl-C or send SIGTERM to stop the sidecar.

## Transport notes

- **TLS and origins:** Standalone gateway upstreams must use trusted HTTPS origins (or explicit `127.0.0.1` HTTP for local models, or `transport.allow_insecure_http: true` for cleartext HTTP to non-loopback hosts over a trusted encrypted tunnel). HTTPS explicitly enables libcurl peer certificate and hostname verification. For upstreams signed by a private CA, set `LLMPROXY_CA_BUNDLE` to an absolute PEM CA bundle path; never point it at an untrusted bundle. Redirects and ambient proxy environment variables are ignored; an explicit per-provider `proxy` URL can be configured and never falls back to a direct connection on proxy failure.
- **Concurrency model:** `src/main.zig` uses an `otpz` supervisor with worker threads. Blocking libcurl multi loops live on worker threads off the `otpz` scheduler, owning their own sockets and bounded buffers.
- **Bounded memory and backpressure:** Transport loops bound concurrent transfers and reserved request bodies, returning HTTP 503 when capacity is exhausted. Streaming responses pause upstream reads before a chunk would exceed per-stream output buffers and resume after the client drains. Truncated responses never emit a fabricated terminal chunk.
- **HTTP framing:** HTTP/1.1 upstream with one request per client connection, explicit header allowlists, bounded header and body sizes, and no pipelining, request compression, or `Expect` handling. Client disconnects cancel the corresponding upstream transfer. See [Design](DESIGN.md) for gateway routing, timeout, and limit details.

## Migrating from ExHub and benchmarking

Standalone llmproxy does **not** require ExHub (an external Elixir/Erlang LLM gateway) or Erlang/Elixir. If you already operate ExHub and want to migrate routes or compare transport behavior, the optional tools in `migration/` and `bench.py` / `bench.exs` work against a **local ExHub checkout and release build** that you supply:

- **Offline route migration:** See [ROLLOUT.md](migration/ROLLOUT.md), [QUALIFICATION.md](migration/QUALIFICATION.md), and [ROLLBACK.md](migration/ROLLBACK.md). Keep exports and generated candidate configs in private `0700` directories (gitignored), and verify them offline against local mocks with `python3 migration/verify.py PRIVATE_EXPORT_DIR`. Never publish imported routes until credential ownership has been reviewed.
- **Historical usage import:** [Importing ExHub daily usage](migration/TOKEN_USAGE.md) loads historical usage into the SQLite ledger and dashboard.
- **Transport comparison:** Running `python3 bench.py` from an ExHub checkout (with development Erlang/Elixir on `PATH`) measures ExHub's `Exhub.ProxyClient` against a local HTTP mock via `bench.exs`. It is not part of `zig build test` and never contacts an external service.

## Security and license

llmproxy is a local or private-tunnel gateway, not a public edge reverse proxy. Keep it on loopback (or a verified WireGuard tunnel), keep the admin socket on a `0600` Unix socket, store only `env:NAME` references in config, and remember that PII redaction and budget counters are heuristics rather than guarantees.

See [SECURITY.md](SECURITY.md) for the full threat model and private vulnerability reporting. To contribute, see [CONTRIBUTING.md](CONTRIBUTING.md).

Licensed under the [MIT License](LICENSE).
