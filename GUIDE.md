# llmproxy user guide

llmproxy exposes a single authenticated API in front of one or more model providers. This guide covers both sides of that connection:

- **Connecting to an existing gateway:** Start with [Connect a client](#connect-a-client).
- **Running your own gateway:** Jump to [Build and run](#build-and-run).

The standalone gateway does not require ExHub, Erlang, or Elixir. Its optional no-argument sidecar mode is a separate, unauthenticated legacy transport (see [SECURITY.md](SECURITY.md#authentication-and-credentials)).

## Connect a client

Ask the operator for a base URL and a **gateway client token**, not a provider key. Configure an OpenAI-compatible client as follows:

| Setting | Value |
| --- | --- |
| Base URL on the gateway host | `http://127.0.0.1:9071/v1` if configured on port 9071 |
| Base URL on a WireGuard peer | `http://<gateway-tunnel-ip>:9071/v1` |
| API key | Client token supplied through the client's secret manager |
| API | Chat Completions, or Responses if the route permits it |
| Model | An exact `id` returned by `GET /v1/models` |

Use `/v1` once. A client that appends `/v1` itself needs only the origin. On another machine `127.0.0.1` means that machine, not the gateway. HTTP is not TLS: use loopback or a verified WireGuard route, never an untrusted LAN or public proxy.

### Check access without generating tokens

The following shell examples assume a secret manager has injected `LLM_CLIENT_TOKEN`. Do not paste the token into a command or enable shell tracing. This helper sends the header on stdin, bypasses HTTP proxies, and does not follow redirects.

```sh
base=http://127.0.0.1:9071/v1
llm_request() {
  : "${LLM_CLIENT_TOKEN:?Inject a gateway client token first}"
  printf 'Authorization: Bearer %s\n' "$LLM_CLIENT_TOKEN" |
    curl -q --noproxy '*' --header @- --silent --show-error --fail-with-body "$@"
}
llm_request "$base/models"
```

Expect a JSON `data` array. The model list checks gateway access, **not** upstream availability, balance or support for every endpoint. Without a token the same request should return HTTP 401.

### Generate a response

These requests can incur provider charges. Substitute a model from your list. For incremental output, use `--no-buffer` and `"stream":true` together:

```sh
llm_request --no-buffer "$base/chat/completions" \
  -H 'Content-Type: application/json' \
  --data '{"model":"qwen3.6-flash","messages":[{"role":"user","content":"Reply OK"}],"stream":true}'
```

A complete Chat event stream ends in `data: [DONE]`. An HTTP 200 alone does not prove completion. If the connection breaks, treat the result as partial; do not automatically repeat an operation that could incur a second charge or execute a tool twice.

For a route accepting the Responses API, the request uses `input` instead of `messages`:

```sh
llm_request "$base/responses" -H 'Content-Type: application/json' \
  --data '{"model":"qwen3.8-flash","input":"Reply OK","stream":false}'
```

The gateway also implements Anthropic Messages and Gemini formats. These require explicit compatible routes. Conversion is not lossless for every provider feature; see [protocol conversion and boundaries](DESIGN.md#protocol-conversion-and-boundaries).

## Build and run

Use Zig 0.17, libc, pthreads, libcurl, SQLite 3 with JSON support, PCRE2 (`libpcre2-8`), libevent 2.1, and `pkg-config`. Python 3 is required for the local tests, and Node.js is optional for the dashboard UI and TypeScript adapter tests. On macOS, install Xcode Command Line Tools and `brew install pcre2 libevent sqlite curl pkg-config`. The first build may fetch the pinned otpz dependency. Run from the repository root:

```sh
# macOS: select the Homebrew curl installed above for high concurrency.
zig build -Doptimize=ReleaseSafe -Dcurl-prefix="$(brew --prefix curl)"
# Other platforms with poll-capable system libcurl:
# zig build -Doptimize=ReleaseSafe
bin=./zig-out/bin/llmproxy
"$bin" --version
"$bin" config validate --config config/example.json
"$bin" routes explain --config config/example.json --model fast \
  --client editor --endpoint chat --tokens 100000
```

The example resolves `fast` to `qwen3.6-flash` on `moark`. `routes explain` uses static configuration and the supplied token estimate, not current health, rotation or actual billing. It does not send a prompt.

### Create an isolated configuration

Use a new private directory and an unused port, **not** a running service's config. This minimal example serves Chat only. The provider must accept the selected model and use a trusted HTTPS origin. `env:` strings name variables, not their values.

```sh
umask 077
work=$(mktemp -d)
cat > "$work/gateway.json" <<'JSON'
{
  "version": 1,
  "server": {"http_port": 19081},
  "gateway": {
    "clients": [{"name":"editor","secret":"env:LLM_CLIENT_TOKEN","models":["qwen3.6-flash"]}],
    "credential_pools": [{"name":"moark","credentials":[{"name":"primary","secret":"env:MOARK_API_KEY"}]}],
    "providers": [{"name":"moark","protocol":"openai","base_url":"https://api.moark.com/v1","models":["qwen3.6-flash"],"pool":"moark"}],
    "routes": [{"name":"chat","provider":"moark","endpoint":"chat"}]
  }
}
JSON
"$bin" config validate --config "$work/gateway.json"
```

Inject independent client and provider credentials into the gateway process using your secret manager. `validate` checks structure and semantics without secrets; `check` resolves the references. Neither proves the provider accepts the key.

```sh
"$bin" config check --config "$work/gateway.json" &&
  "$bin" serve --config "$work/gateway.json"
```

Use a second shell with **only** the client credential and set `base=http://127.0.0.1:19081/v1` before using `llm_request`. Stop the foreground process with Ctrl-C once and allow it to drain.

### Extend the configuration

- [Example and includes](config/example.json): keep included files beside the root JSON. The example weights are illustrative, not prices.
- [Operations example](config/operations.json): quotas, balancing, administration and persistence. Use absolute paths under an existing owner-only directory (0700) for `admin_socket` and `usage_db`.
- [WireGuard](README.md#optional-wireguard-access-macos): opt-in second listener for macOS. No wildcard bind. Changing listeners requires a restart.
- [Configuration schema](config/schema.json) and [design](DESIGN.md): fields, routing order, conversion, limits and reload behavior.
- [Security policy](SECURITY.md) and [contributing guide](CONTRIBUTING.md): deployment boundaries and development workflow.

## Troubleshooting

| Symptom | Check first |
| --- | --- |
| Connection refused or timeout | Process readiness, exact port and VPN route. A disconnected tunnel does not disable loopback. |
| 401 | Check that the client has a gateway token. If model listing works, investigate upstream credentials separately. |
| 403 or 404 | Check the client model allowlist, alias, endpoint and matching route. |
| 429 or 503 | Check local quotas, capacity, credential cooldown, breaker and provider status before retrying. |
| 502 or incomplete stream | Check upstream connectivity and terminal events. Do not replay a dispatched generation blindly. |
| No usage row | Check `usage_db`, completion and asynchronous persistence. Missing usage or pricing is not evidence of zero cost. |

Keep the admin socket off the network. For authenticated client troubleshooting share status codes and timings, not request headers, prompts, raw logs or credentials.
