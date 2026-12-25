# Roadmap

## Shipped (0.9.x)

- **Gateway core:** versioned JSON config with includes and schema, offline `config validate` and `config check`, model aliases and modifiers, client-scoped authorization, credential pools, and per-client model/endpoint ACLs.
- **Protocols:** native OpenAI Chat, Responses, Anthropic Messages, and Gemini generate/stream endpoints, plus opt-in cross-protocol text and function-call conversion.
- **Policy:** PII text redaction (on by default, no client opt-out), configurable transforms, and client/provider/model-namespaced Chat reasoning restoration.
- **Operations:** loopback and private Unix socket listeners, optional macOS WireGuard /24 listener, process-local rate/token/budget admission, passive circuit breakers and key cooldowns, private `0600` admin socket, validated atomic reload, and bounded drain.
- **Observability:** optional SQLite usage ledger, JSON/CSV export, opt-in access logging, and a separate authenticated usage dashboard.
- **Client integrations:** opt-in gptel (Emacs) and AiderDesk adapters using secret-manager injection so editor processes never hold tokens.

## Planned / under consideration

- **Inbound TLS and reverse-proxy guidance:** reference deployment profiles with documented TLS termination boundaries (llmproxy itself remains loopback/tunnel-first).
- **Durable and multi-process quota accounting:** persistent rate/budget counters and cross-process coordination.
- **Active health checks and retention:** optional active provider probes and built-in retention policies for the usage ledger and access logs.
- **Broader protocol fidelity:** expanded vendor-specific thinking, multimodal, and structured-output conversion with explicit compatibility matrices.
- **Non-macOS portability:** verify and document non-macOS platforms beyond macOS (WireGuard listener integration is currently macOS-only).

## Non-goals and invariants

- Never automatically replay a dispatched generation.
- Never silently treat a stream missing its protocol terminal marker as complete.
- Never bind wildcard addresses by default or pass client authorization through as provider credentials.
