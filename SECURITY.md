# Security policy

## Supported versions

Security fixes target the latest tagged release on `main`. Older tags are not maintained separately.

## Reporting a vulnerability

Please do **not** open a public GitHub issue for a suspected vulnerability.

Use GitHub's **Report a vulnerability** button under this repository's **Security** tab (Private Vulnerability Reporting) to share details privately. If that is not enabled yet, open a minimal public issue asking for a private contact channel without including exploit details, proofs of concept, or secrets.

Include:
- The affected version or commit and operating system.
- Configuration shape involved (redact all tokens, keys, hostnames, and paths that are private to you).
- Reproduction steps or a minimal proof of concept using synthetic credentials and loopback mocks.

We aim to acknowledge reports within 7 days.

## Security model and deployment boundaries

llmproxy is a **local or private-tunnel gateway**, not a public edge reverse proxy:

- **Loopback by default.** `server.http_port` binds `127.0.0.1` only. Cleartext HTTP is acceptable only on loopback or an encrypted tunnel such as the optional macOS WireGuard listener. Do not expose the HTTP listener to an untrusted LAN or the public internet, and do not put it behind a reverse proxy without separately securing TLS and header handling.
- **Authentication is required in `serve` / gateway mode.** Client tokens must be at least 24 characters and are checked with constant-time digest comparison. Provider credentials come from `env:NAME` references and are never accepted from client headers. Client tokens and provider keys must not be shared.
- **Legacy sidecar mode is unauthenticated.** Running `llmproxy` with no arguments (using `LLM_SOCKET` and `LLM_ORIGIN`) is a development/compatibility transport: it has no client authentication, no PII redaction, and no accounting. It requires a `0700` owner-only socket directory and forwards client-supplied authorization headers to the configured origin. Do not use it to expose a provider to untrusted callers.
- **Management and dashboard.** The admin Unix socket (`0600`) is the management boundary; never expose it over TCP. The dashboard (`llmproxy dashboard`) runs as a separate process with an independent `LLMPROXY_DASHBOARD_TOKEN`, HttpOnly/SameSite=Strict session cookies, CSRF header checks, and Origin/Host verification.
- **Secrets in configuration and logs.** Configuration files contain `env:NAME` references only — never literal keys. Config parse errors avoid printing config values. Access logs record metadata and usage counters, not prompt bodies, and are opt-in (`access_log: true`).
- **PII redaction is heuristic, not a guarantee.** Text redaction (`redact`, on by default for providers) covers common patterns in message text, not tool arguments, opaque media, arbitrary metadata, or upstream responses. Review what you send to external providers.
- **No automatic replay and no silent completion.** Dispatched generations are never replayed automatically. Streams that end without the upstream protocol's terminal marker are treated as incomplete and do not publish successful usage or reasoning-cache entries.

If you suspect credential exposure, rotate the affected provider keys and gateway client tokens immediately, isolate the instance, and drain it via its private admin socket.
