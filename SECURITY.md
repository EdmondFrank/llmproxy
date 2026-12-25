# Security policy

## Supported versions

Security fixes target the latest tagged release on `main`. Older tags are not maintained separately; please reproduce suspected vulnerabilities on the latest release or current `main` before reporting.

## Reporting a vulnerability

Please do **not** open a public GitHub issue containing details of a suspected vulnerability.

Use GitHub's **Report a vulnerability** button under this repository's **Security** tab (Private Vulnerability Reporting) to share details privately. If Private Vulnerability Reporting is not enabled on the repository, open a minimal public issue asking the maintainer for a private contact channel—without including exploit details, proofs of concept, or secrets.

Please include:

- The affected version or commit and operating system.
- The relevant configuration shape, with tokens, keys, private hostnames, and personal filesystem paths redacted.
- Reproduction steps or a minimal proof of concept that uses synthetic credentials and local loopback mocks.

We aim to acknowledge reports within 7 days. Please allow time for a fix and coordinated disclosure before publishing details.

If you believe live credentials have been exposed, rotate the affected provider API keys and gateway client tokens immediately, isolate the instance, and drain it via its private admin socket or SIGTERM.

## Security model and deployment boundaries

llmproxy is a **local or private-tunnel gateway**, not a public edge reverse proxy. Understanding where its security boundaries sit is essential to deploying it safely.

### Network listeners and TLS

- **Loopback by default.** `server.http_port` binds `127.0.0.1` only. Cleartext HTTP is acceptable only on loopback or inside an encrypted tunnel such as the optional macOS WireGuard listener. Do not expose the HTTP listener to an untrusted LAN or the public internet.
- **No wildcard fallback.** llmproxy does not fall back to wildcard binding. If configured loopback or Unix socket listeners fail to bind, startup fails.
- **Optional WireGuard listener (macOS).** WireGuard access is opt-in and verifies the VPN service UUID, WireGuard subtype, connected `utun` interface, private IPv4 address, and `/24` mask. New tunnel admissions stop if the tunnel disappears or mismatches; loopback remains available. Traffic on the tunnel listener is still cleartext HTTP carried inside WireGuard, so verify peer routing and only admit trusted `/24` peers.
- **Reverse proxies.** Do not place llmproxy behind a reverse proxy on an untrusted network without separately securing TLS termination, client header handling, and authentication boundaries. llmproxy itself does not terminate inbound TLS and does not send browser CORS headers.

### Authentication and credentials

- **Gateway mode (`serve --config`) requires authentication.** Client tokens must be at least 24 printable non-space characters and are compared using constant-time digest comparison. Generate high-entropy, independent client tokens and never share them across clients.
- **Provider credentials come only from configuration.** Provider secrets are referenced as `env:NAME` and injected into the gateway process environment. Client-supplied authorization headers, cookies, and arbitrary headers are never forwarded upstream as provider credentials.
- **Keep client tokens and provider keys separate.** Never reuse a provider API key as a gateway client token, and never give clients direct access to the gateway process environment.
- **Legacy sidecar mode is unauthenticated.** Running `llmproxy` with no arguments (`LLM_SOCKET` and `LLM_ORIGIN`) is a legacy development/compatibility transport. It has **no client authentication, no PII redaction, and no usage accounting**, and it forwards client-supplied `Authorization` headers to the configured origin. It requires a `0700` owner-only socket directory and an absolute socket path. Do not use it for real provider keys or expose it to untrusted callers.

### Management socket and dashboard

- **Admin Unix socket.** Management listens only on an optional `0600` Unix socket (`admin_socket`) inside an existing `0700` owner-only directory. Local filesystem permissions are the administrative authorization boundary—never expose the admin socket over TCP, a reverse proxy, or SSH port forwarding to untrusted users.
- **Separate usage dashboard.** The dashboard (`llmproxy dashboard`) runs as a separate process with its own `LLMPROXY_DASHBOARD_TOKEN`, `HttpOnly`/`SameSite=Strict` session cookies, CSRF header checks, and `Origin`/`Host` verification. Run it as a separate service, never inside the inference process. See [docs/dashboard.md](docs/dashboard.md).

### Data protection and limits

- **Secrets in configuration and logs.** Configuration files contain `env:NAME` references only, never literal keys. Config parse and validation errors report error classes rather than printing config values. Access logs (`access_log: true`, off by default) record metadata and usage counters, not prompt bodies; see [docs/logging.md](docs/logging.md). Use synthetic data when sharing configs or logs in bug reports.
- **PII redaction is heuristic, not a guarantee.** Provider `redact` defaults to `true` and scans message text, system prompts, instructions, and text blocks for common patterns. It does **not** scrub tool arguments, opaque media, arbitrary metadata, or upstream responses, and it can both over-match and under-match. Review what you send to external providers, and do not treat redaction as a compliance boundary.
- **Budget and admission counters are estimates.** Process-local rate, token, and daily USD limits reserve estimated input tokens (`ceil(bytes / 4)`) plus requested output tokens. Tokenizer differences, pricing changes, and ambiguous disconnects can cause actual provider charges to differ. Enforce hard spending caps at the provider as well. Counters reset on process restart and are not shared across hosts.
- **No automatic replay and no silent completion.** Dispatched generations are never replayed automatically, which avoids duplicate charges and repeated tool side effects. Streams that end without the upstream protocol's terminal marker are treated as incomplete and do not publish successful usage rows or reasoning-cache entries. Client timeouts and disconnects should be handled as potentially partial operations.

### Filesystem and upstream trust

- **Private Unix socket directories.** Every Unix socket listener (gateway, legacy sidecar, and admin) requires an existing `0700` owner-only parent directory, and sockets are created under restrictive permissions.
- **Configuration includes.** Includes are relative `.json` paths without parent traversal or globs. Keep the root configuration and its include targets (including symlink targets) in a trusted directory.
- **Trusted upstreams and CAs.** Gateway providers must use HTTPS (or explicit `127.0.0.1` HTTP for local services, unless `transport.allow_insecure_http: true` is explicitly set for an upstream reachable only over an authenticated encrypted overlay, since cleartext HTTP exposes prompts and provider credentials). Certificate and hostname verification are always enabled; `LLMPROXY_CA_BUNDLE` should point only to a trusted PEM bundle. Explicit per-provider proxies must be trusted, and a proxy failure never falls back to a direct connection.
