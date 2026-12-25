# Roadmap

This document summarizes what llmproxy currently provides and where future development is headed. Planned items are directions for exploration, not committed delivery dates. If you want to discuss or contribute to an item, open an issue first (see [CONTRIBUTING.md](CONTRIBUTING.md)).

## Current capabilities (0.9.x)

- **Gateway core:** Versioned JSON configuration with includes and JSON Schema validation, offline `config validate` and credential-aware `config check`, model aliases and variant modifiers, client-scoped authorization, credential pools, and per-client model and endpoint permissions.
- **Protocols:** Native OpenAI Chat Completions, OpenAI Responses, Anthropic Messages, and Gemini `generateContent` / `streamGenerateContent` endpoints, plus opt-in cross-protocol text and function-call conversion.
- **Policy:** Heuristic PII text redaction (enabled by default, with no client opt-out), configurable request transforms, and client/provider/model-namespaced Chat reasoning restoration.
- **Operations:** Loopback and private Unix socket listeners, an optional macOS WireGuard `/24` listener, process-local rate, token, and budget admission, passive circuit breakers and credential cooldowns, a private `0600` management socket, validated atomic reload, and bounded draining.
- **Observability:** Optional SQLite usage ledger with JSON/CSV export and CLI reporting, opt-in metadata access logging, Prometheus metrics, and a separate authenticated usage dashboard.
- **Client integrations:** Opt-in Emacs (`gptel`) and AiderDesk adapters that use secret-manager injection so editor processes never hold provider credentials.

## Under consideration

- **Inbound TLS and reverse-proxy deployment profiles:** Documented reference deployments and guidance on TLS termination boundaries (llmproxy itself remains loopback- and tunnel-first).
- **Durable and multi-process quota accounting:** Persistent rate and budget counters and coordination across multiple gateway processes.
- **Active health checks and retention controls:** Optional active provider health probes and built-in retention policies for the usage ledger and access logs.
- **Broader protocol fidelity:** Expanded vendor-specific reasoning, multimodal, and structured-output conversion backed by explicit compatibility matrices.
- **Non-macOS platform qualification:** Test and document supported non-macOS platforms (the optional WireGuard listener integration is currently macOS-only).

## Design invariants and non-goals

Some constraints are deliberate parts of llmproxy's security and reliability model, not missing features on the roadmap:

- **Never automatically replay a dispatched generation.** Retrying after dispatch risks double billing and duplicate side effects.
- **Never silently treat an incomplete stream as complete.** A stream that ends without its protocol's terminal marker is incomplete, regardless of HTTP status.
- **Never bind wildcard addresses by default or pass client authorization upstream.** Clients authenticate to llmproxy with gateway tokens; provider credentials come only from configured secret references.

See [DESIGN.md](DESIGN.md) and [SECURITY.md](SECURITY.md) for the full behavioral and security contracts.
