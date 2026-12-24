# Gateway roadmap

- **8A–8C foundation:** versioned configuration, includes, validation, CLI,
  named providers, routing, model variants, client authorization and credential
  pools on the existing Unix transport. Standalone mode is not deployed.
- **8D implemented:** loopback HTTP and private Unix listeners, explicit outbound
  proxy policy and active transfer limits per provider. No non-local exposure.
- **8E implemented:** policy transforms, text redaction and client-scoped Chat reasoning restoration.
- **8F foundation:** native and opt-in cross-format text and function calls; extend coverage of provider-specific semantics before migration.
- **8G foundation:** bounded usage tracking, SQLite storage and grouped statistics; add reconciliation and retention before using for billing.
- **8H implemented:** process-local admission controls, passive health, grouped
  load balancing and credential cooldown. Persistent multi-process enforcement
  and active provider probes are future work.
- **8I implemented:** private admin socket, metrics, validated runtime reload
  for stable identities, key-reference changes and bounded draining.
- **8J measured, migration blocked:** [qualification](migration/QUALIFICATION.md)
  records HY4 accounting and credential review gaps.
- **8K:** native SSE termination fixed; 120 waves at 500 active streams passed.
- **9:** separately approved migration. Do not route live generation traffic or
  remove ExHub policy/observability until parity, isolation and rollback pass.
