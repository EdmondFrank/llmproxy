# llmproxy — gateway design

This document describes llmproxy's runtime architecture, routing and policy contracts, protocol boundaries, and operational behavior. For client setup see the [user guide](GUIDE.md); for deployment boundaries and vulnerability reporting see the [security policy](SECURITY.md).

- [Two explicit modes](#two-explicit-modes)
- [Configuration and lifetime](#configuration-and-lifetime)
- [Request path](#request-path)
- [Listeners and upstream policy](#listeners-and-upstream-policy)
- [Policy and redaction](#policy-and-redaction)
- [Protocol conversion and boundaries](#protocol-conversion-and-boundaries)
- [Optional usage ledger](#optional-usage-ledger)
- [Admission and routing policy](#admission-and-routing-policy)
- [Management and lifecycle](#management-and-lifecycle)
- [ExHub migration compatibility](#exhub-migration-compatibility)

## Two explicit modes

`serve --config FILE` starts an authenticated, independent HTTP/1.1 service on a
private Unix socket and/or IPv4 loopback port. No ExHub, BEAM, vault service or provider SDK is needed.
Running with no arguments preserves the legacy fixed-origin transport for existing ExHub deployments.
Never treat legacy transport mode as a gateway: it trusts the calling process and
forwards upstream authorization. The two modes cannot share a socket.

## Configuration and lifetime

`config/schema.json` describes version 1. `config/example.json` is a root file;
its includes contain the `#/$defs/sections` shape. JSON arrays preserve rule order.
The main `gateway` sections come first, then the explicit relative `.json` files
in order. Includes cannot name a parent, use globs, nest includes or redefine
objects. Use a trusted configuration directory including the targets of symlinks.
Maximum 32 includes, 1 MiB/file, 4 MiB aggregate, 1024 entries/section.

The Zig loader checks types (including implicit string-to-number conversions),
unknown and duplicate fields, references, patterns, weights, endpoints, and alias
chains before binding secrets or creating the socket. `config validate` and
`routes explain` work offline without secrets; `config check` resolves every
reference, as does `serve`. `config show` gives counts, not a config dump.
Errors identify an error class, never config values. The schema is an editor aid;
semantic checks such as cross-file uniqueness require the CLI.

Startup publishes the validated snapshot before otpz starts the four workers.
Reload constructs the next snapshot off the transport path, then swaps it under
a reader/writer lock. Headers and URLs are copied during dispatch. Long-lived
transfers own their accounting, conversion and health metadata and never need
the old snapshot. Only preparation, not network I/O, holds a read lock.

## Request path

1. `main.zig` selects the command. `io.c` requires an owner-only (`0700`) parent
   directory for every Unix socket listener (gateway and legacy sidecar) and
   creates sockets under `umask(0077)`. One HTTP request per connection, 16 KiB
   head and 8 MiB body.
2. `gateway.zig` authenticates before reserving the request body. Supply exactly
   one `Authorization: Bearer ...` or `x-api-key` header. Every client token is
   independently generated, at least 24 printable non-space bytes; use high-entropy
   random values. Client digests are compared with the standard timing-safe API.
   Environment injection must be limited to required variables. No literal
   credentials, shared client/provider values or duplicate client tokens.
3. Authenticated `GET /v1/models` lists reachable explicit IDs and aliases for
   that client at zero estimated input tokens, not wildcard expansions. The local
   response must fit the output buffer. No upstream catalog call.
4. POST supports exact `/v1/chat/completions`, `/v1/responses`, `/v1/messages`
   paths without queries. JSON must be an object with a model, nesting <=64.
   Native routing is the default. See [Protocol conversion and boundaries](#protocol-conversion-and-boundaries) for conversion and Gemini endpoints.
5. `routing.zig` resolves a single alias then Qwen variant modifiers (compatible with ExHub syntax). Supported
   Chat suffixes after `--`, separated by `+`: `think`, `no-think`, `keep-think`,
   `no-keep-think`, `effort-low`, `effort-medium`, `effort-xhigh`, `kv-key=value`.
   Unknown combinations remain literal model names. Rules and client permissions
   operate on the normalized base. Patterns are exact, `*`, or a trailing star;
   matches are case-sensitive. Highest matching priority wins, ties use first
   declaration. Optional `client`, `endpoint`, `model`, `min_tokens` must all
   match. Provider model allowlist and protocol must match too. No implicit target.
6. A `pool` selects a named credential list. `priority` uses its first entry;
   `round_robin` rotates on dispatch, not on explanation; `minimum_cost` compares
   token weight × estimated input tokens vs flat request weight. A cost tie
   prefers flat billing, then declaration order. The live estimate is ceil(raw
   JSON bytes / 4), not a tokenizer or billing guarantee. Weights in the example
   are illustrative. All configured keys must resolve; there is no retry on failure.
7. Only trusted base URLs (HTTPS, or explicit IPv4 loopback HTTP) determine
   upstream authority. URLs include a base path and no trailing slash. Provider
   auth is rebuilt using Bearer or Anthropic x-api-key and version 2023-06-01.
   No inbound credentials, cookies or arbitrary headers are forwarded. Responses
   stream through the existing bounded libcurl multi loops. The gateway policies below apply before dispatch. Usage persistence is opt-in; local admission limits apply only when configured.

CLI decisions report provider/credential labels only. Local failures use HTTP
400 (malformed), 401 (authentication), 403 (model denied), 404 (no route),
413 (size), 502 (upstream), or 503 (capacity). No response replay.

## Listeners and upstream policy

`server.http_port` (1–65535) always binds 127.0.0.1. `server.unix_socket`
may be used instead or in addition. Failure of either configured local listener
prevents startup. The optional macOS WireGuard listener uses the same port and
authentication. It checks the VPN service UUID, WireGuard subtype, connected
utun, private IPv4 and /24 mask about every two seconds. A single IP_BOUND_IF
listener is duplicated into worker loops; generation changes retire the old
descriptors without closing an fd under a poll. Admission checks the peer /24
and inherited interface scope before allocating a stream. Loss of the tunnel
stops new VPN admissions, not loopback traffic. HTTP is plaintext locally;
no public binding, inbound TLS termination, browser CORS or unauthenticated mode.
Do not publish it via a reverse proxy without separately securing that boundary.

Each provider's optional `transport` config controls `max_connections` (128
active transfers across all threads, not an idle pool size), `connect_timeout_ms`
(8000), `request_timeout_ms` (600000), and `idle_timeout_ms` (120000, includes
waiting for the first forwarded header). Saturation returns 503. The optional
`proxy` is an explicit HTTP or HTTPS URL with host and port, no userinfo, path
or embedded credentials. Ambient proxy variables are ignored. HTTPS explicitly enables libcurl peer
and hostname verification; `LLMPROXY_CA_BUNDLE` (absolute PEM path) optionally
supplies a private CA trust bundle. A proxy failure never switches to a direct connection.
Use trusted proxies only and avoid proxying plaintext loopback requests.
By default provider `base_url` must be HTTPS or explicit `127.0.0.1` HTTP.
Setting `transport.allow_insecure_http` to `true` (default `false`) also allows
cleartext `http://` base URLs to non-loopback hosts. This sends prompts and
provider credentials unencrypted on the wire: use it only across an authenticated
encrypted overlay (such as WireGuard or Tailscale), and omit `proxy` for direct
routes to that host. Non-loopback HTTP providers still require a credential pool.

## Policy and redaction

`gateway.transforms` is an ordered array. Every matching rule runs. Match
`model` (normalized pattern), `provider` and/or `endpoint`. See
`config/exhub-transforms.json` for the optional ExHub Chat profile. A rule can
normalize temperature to 0.7 when absent or outside 0–1, remove top-level
parameters, fill defaults, set scalar values, map roles, fill empty tool-call
content, and enable reasoning restoration. Protected fields such as `model`,
`messages`, `tools`, `input` and `stream` cannot be directly replaced. Model
suffix overrides apply last. Allowlisted static headers merge case-insensitively;
later rules win. Caller credentials and custom headers never pass through.

Provider `redact` defaults to true. PCRE2 scans message text, system prompts,
Responses inputs, instructions and text blocks for common emails, phone numbers,
card-like numbers, IDs, credential-like values and URLs. It uses category tags
and neutralizes matched remote image URLs. No client opt-out. These heuristics
can over- or under-match and are not exhaustive PII coverage. Tool arguments,
opaque media, arbitrary metadata and upstream responses are not scrubbed.

`restore_reasoning` applies only to Chat. Cache keys include authenticated client,
provider, normalized model and tool-call ID. Process-local storage holds 256
entries, each valid for two hours; expiration is checked on lookup. Reasoning
is collected separately for up to eight choices and 16 tool IDs per choice,
32 KiB total reasoning per transfer, 128 KiB per JSON document or SSE data line.
Only successful upstream completion publishes, requiring `[DONE]` for SSE.
Invalid or oversized events skip caching without blocking the response. This
collector expects one JSON value per SSE data line. A miss uses ExHub's `.`
fallback. Explicit reasoning is not overwritten. Nothing persists across restarts.

## Protocol conversion and boundaries

The incoming endpoint identifies the client format. Explicit provider targets:

| protocol | upstream path appended to base_url | authentication |
|---|---|---|
| openai | /chat/completions, or /responses when native | Bearer |
| responses | /responses | Bearer |
| anthropic | /messages | x-api-key |
| gemini | /models/{model}:generateContent or :streamGenerateContent?alt=sse | x-goog-api-key |

Gemini clients use `/v1beta/models/{model}:generateContent` or
`/v1beta/models/{model}:streamGenerateContent?alt=sse`. Model IDs in the path
are restricted to alphanumerics, dots, underscores and hyphens. Never put
credentials in the URL. The gateway still requires its own client token.

Provider `convert: true` opts into translating eligible routes to the named
upstream. OpenAI in this mode means Chat, including for Responses clients.
Request policies run before decoding to canonical messages. Shared semantics:
text, system instructions, simple function declarations/calls/results, max
output tokens, temperature and top-p. This is **not** lossless SDK parity.
Unsupported options such as explicit tool choice, stateful Responses IDs,
structured output and image parts can return 400. Unmapped vendor options may
not survive translation. Use native routing for multimodal, parallel choices,
signed thinking, strict schemas, provider-specific tools and extended metadata.

Response conversion emits text incrementally. Tool argument fragments are
assembled by index and emitted at completion (16 slots, 128 KiB total). Chat
reasoning_content can become a Responses summary before text. The exchange
buffers at most 1 MiB per SSE event or JSON response, with a bounded outgoing
batch. Converted Responses also retain text for the completed event. Unsupported
or malformed upstream events after HTTP commitment can truncate a converted
response; do not treat HTTP 200 alone as successful completion. No replay.
Native observation does not replace the forwarded bytes. The Chat reasoning
cache remains scoped to native Chat routes.

## Optional usage ledger

The SQLite writer starts only for a configured `usage_db`. The database must
be in a private owner-only directory. WAL, a single writer and a bounded queue
of 2048 rows keep disk work off transport threads. Normal shutdown drains the
queue. Pressure, write failures or abrupt termination can lose records. No
retention job, hard quota or invoice reconciliation is included.

Each successfully parsed complete upstream HTTP 200 generation produces one
row, not one per event. Incomplete SSE and malformed or oversized responses
are omitted. Disconnect before completion is not a billing signal. Native or
converted cumulative counts are taken from the last supplied input/output
fields, including separate Anthropic updates. Missing counts use approximate
bytes/4 and mark the row estimated. Rates are provider-level USD per million
input and output tokens; no cached-token discounts, flat request fees, separate
reasoning fees or provider tokenizer guarantees. Missing pricing stores NULL;
reports sum known costs only and count unpriced rows. Store only timestamp,
client/provider/model labels, token counts, estimate flag and cost. Do not
include sensitive identifiers in labels. The report is all-time by tuple.
Avoid combining these totals with ExHub's ledger for the same proxied requests.

## Admission and routing policy

`config/operations.json` illustrates the field names and sample rates. No limits
are enabled unless configured. Generation POSTs share counters per client name
across worker threads. UTC minute/day boundaries reset the corresponding
counter. Request counts include dispatched failures, but not local rejection.
`requests_per_minute`, `requests_per_day`, `tokens_per_day` and
`budget_usd_per_day` use zero for unlimited. Token and USD limits require a
positive explicit output limit, one candidate, and (for USD) configured prices.
The gateway reserves ceil(input bytes / 4) plus requested maximum output before
sending, then reconciles a valid completion to observed or estimated counts.
HTTP failures release the token/cost reservation. Ambiguous disconnects retain
it until rollover. No automatic replay of a dispatched request.

These are admission estimates, not hard provider spending caps. Tokenizer,
rate, and provider behavior can differ. Counters persist through reload, not
process restarts or across hosts. SQLite provides history, not shared admission
state. Use upstream spending limits for hard financial enforcement.

Route priority and declaration order select a primary. Default `priority` never
crosses to another route. `weighted` samples positive integer weights; `latency`
uses an EWMA of successful transfer time in milliseconds plus the active count,
with unknown latency initially zero. Only rules with the same strategy,
priority, client, endpoint, model pattern and min_tokens as the primary are
eligible. All provider capability checks still apply. Static `routes explain`
shows the primary, not a simulated live distribution. Capacity, breaker or key
exhaustion may produce 503. Selection is not a retry mechanism.

Provider health is passive. Transport failures or 5xx increment the breaker;
after `breaker.failures` (default 5), open for `breaker.cooldown_ms` (30000).
The first eligible request after expiry is a single half-open probe. A non-5xx
HTTP response proves connectivity, not credential validity. HTTP 401, 403 or
429 puts the selected key fingerprint on cooldown (`credential_pools[].cooldown_ms`,
30000 by default) across all pools sharing that secret. Rotation applies on the
next request only. No periodic paid inference probes are issued.

## Management and lifecycle

`admin_socket` is an optional absolute Unix socket path in an existing private
0700 owner directory. The socket mode is 0600. Local filesystem ownership is
the administrative authorization boundary. Never forward it to a public port.
Management accepts one short HTTP/1.x request per connection (4 KiB request
head, no body required). Candidate files must already be on disk.

| Request | Meaning |
|---|---|
| GET /health | Process control loop alive |
| GET /ready | 503 while draining, not a guarantee of upstream availability |
| GET /admin/status, /admin/providers, /admin/usage | Same combined snapshot of current provider health and client counters |
| GET /metrics | Prometheus text: generation, reload failures, rejections, activity, provider errors and latency, observed tokens and cost |
| POST /admin/config/validate | Parse, resolve credentials and check reload compatibility without publishing |
| POST /admin/config/reload, /admin/credentials/reload | Reload complete candidate atomically; SIGHUP is equivalent |
| POST /admin/drain | Stop accepting inference connections, finish existing ones and exit |

Use atomic file replacement for changes. Invalid candidates leave the current
snapshot in service. Listener changes, DB path changes, reordered, added or
removed provider/client identities, or changed upstream base URLs/protocols
require a staged process replacement (409). Rotate keys by changing `env:`
references to separately pre-injected variables. A child cannot see subsequent
changes to its parent's environment. Do not reuse a client identity for a new
tenant. Do not pass secrets in metrics labels or admin requests.

SIGINT/SIGTERM initiates drain, with `drain_timeout_ms` defaulting to 10000
(maximum 300000). The next termination signal forces cancellation. Once drained,
the process exits; an external KeepAlive supervisor can start it again. Disable
supervisor restart explicitly for planned downtime. A queued socket may see a
connection reset on exit. Drain does not migrate active requests to another host.

## ExHub migration compatibility

`requested_model` matches the original ID after recognized variant removal, before alias normalization. `model` matches the resolved ID. Keep distinct requested IDs in separate balancing groups even when they share a target. See [qualification limits](migration/QUALIFICATION.md).

## Response decoding memory

Each I/O worker reuses one lazy Zig arena for exchange and reasoning JSON decoding. Reset after each synchronous decode, including errors, targets at most 256 KiB retained per worker (1 MiB over four workers). This is not a limit on event size or peak working memory. Nested decodes use a separate temporary arena. Exchange and reasoning state, buffered output and libcurl replay data must never borrow the arena across a callback. Worker teardown releases it after stream and curl cleanup.

The private admin `/metrics` endpoint reports `llmproxy_event_scratch_peak_bytes` (largest single reusable arena capacity sampled before reset, not RSS), `llmproxy_event_scratch_oversized_total` (samples above the retention target), `llmproxy_event_scratch_nested_total` (fallback scopes) and `llmproxy_event_scratch_reset_failures_total` (capacity could not be retained). No payload data is exported.

## Transport descriptor limits

At startup the gateway probes the linked libcurl with a readable pipe duplicated at or above `FD_SETSIZE`. Some macOS builds implement `curl_multi_poll` with `select`: even one high-numbered socket can invalidate an entire worker's poll. If the probe fails, reject unsupported listener descriptors, close new out-of-range clients before reading them, and refuse high upstream sockets before connecting. A tunnel duplicate that cannot be polled is closed and retried without broadening its binding. This guard protects existing streams but does not increase capacity. Use a poll-capable libcurl for high concurrency. No dispatched generation is replayed.

The private `/metrics` endpoint reports `llmproxy_curl_fd_limited`, cumulative `llmproxy_curl_fd_rejections_total`, multi poll/perform error counters and worker starts, exits, unexpected exits, connections discarded at unexpected exit, and active connections per worker sampled at poll time. Unexpected exits log only worker index, stage, curl multi result and connection count. Four starts are expected at boot; additional starts indicate replacements.

## Streaming diagnostics

With `access_log` enabled, use `outcome` rather than HTTP status to check completion.
`timeout_reason` distinguishes `request_deadline` after gateway response headers,
`upstream_idle`, and downstream read/write stalls. `pre_header_timeout` may be a
connect or total deadline; standalone transfers use `curl_timeout`. These are
fixed labels, not libcurl error strings. A readable downstream socket after the
request may indicate EOF or pipelining, not necessarily a user cancellation.

`upstream_bytes_received` counts accepted body bytes without paused replays.
`last_upstream_activity_ms` is the elapsed time from request start to the last
accepted body chunk, or null before any body. `downstream_bytes_sent` includes
HTTP headers and framing written to the client socket. `terminal_event_seen`
records the protocol parser's observation, not delivery or successful accounting;
it is null for non-streaming requests. No prompt or response data is recorded.
