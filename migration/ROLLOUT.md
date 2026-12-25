# Moark application routes

## GPTLoad — 2026-12-25

The gateway serves 13 reviewed GPT text IDs alongside 68 Moark IDs for AiderDesk (Chat and native Responses) and Codex (Responses only). No other client gained access. Prefer **llmproxy Responses** in AiderDesk. GPTLoad's `gpt-reserve` alias is included; image generation and `codex-auto-review` are not conversational routes. Catalog metadata lacks pricing and limits. AiderDesk uses local 128,000 input / 8,192 output budgeting caps, not verified upstream maxima. Unknown cost stays unpriced.

The production launcher loads only the gateway's additional `llmproxy-gptload` encrypted scope (`GPTLOAD_API_KEY`, `ENVLESS_ROOT=/path/to/private/envless-vault`). Upstream is `https://your-upstream.example.com/v1` through the loopback HTTP CONNECT proxy on port 7890. No provider credentials enter AiderDesk. Check proxy availability before troubleshooting GPTLoad failures; do not fall back to a different provider.

For offline regeneration use `python3 migration/add_gptload.py BASELINE CATALOG OUTPUT` with a pre-GPTLoad Moark config, a reviewed JSON array of catalog IDs and a fresh private output path. Run `python3 migration/verify_gptload.py BASELINE OUTPUT` and validate the candidate. Do not overwrite the live multi-provider config with a Moark-only rollout. The private `~/Library/Application Support/llmproxy/gateway/before-gptload/` backup contains `start.py`, `gateway.json` and the previous extension `index.ts`. For approved rollback, check for intervening edits, restore launcher and config together, drain inference through the private admin socket, verify both listeners, then restore the extension. Leave the dashboard and ExHub alone.

## Phase 11 — Moark and process stability (2026-12-25)

`kimi-k3.2-flash` is live for all six `moark-apps` identities (45 models / 68 IDs), not the restricted three-model local client. The upstream requires temperature 1; the scoped rule restores reasoning and supplies the standard failover header. Isolated Pi streaming test: one ping tool, two completions, 488 input + 100 output tokens. Existing static client model lists are independent of gateway discovery. For regeneration use the reviewed Moark catalog containing the exact ID, retain the live WireGuard server block and run `migration/verify_rollout.py` before promotion. Pre-change private backup: `gateway/gateway-before-kimi-32-flash.json` under the support root. Compare against current config before reverting, validate then reload through the admin socket.

The old 1% ExHub canary was reverted to `backend: :elixir, sockets: %{}`. Its LaunchAgent is unloaded and archived at `~/Library/Application Support/llmproxy/retired-moark.plist`. To restore only if approved, move the plist back to LaunchAgents, bootstrap it, verify the private socket, then restore the 1% GET-only canary. Never restart ExHub for this.

Inference 0.9.1 is live on 9071 after idle checks, atomic symlink switch and graceful drain. Launchd KeepAlive brought up both listeners in 1.06 seconds. Authenticated Pi model discovery returned 68 IDs including Kimi; unauthenticated requests returned 401 on both addresses. Dashboard 0.9.0 remains separate on 9072. Retain `llmproxy-0.8.2` for rollback. ReleaseSafe 0.9.1 skips supervisor RPCs until a worker exits. Compare `vmmap -summary PID` physical footprint, not RSS alone. In two isolated idle processes sampled at 5 and 120 seconds: 0.8.2 grew 10.4 → 14.4 MiB; candidate held 10.1 MiB. A forced worker initialization failure launched exactly one replacement. Deployment requires separate approval, drained traffic and a monitored cutover; keep old binaries for rollback.

## Phase 9A: isolated Moark application routes

Version 0.8.2 adds case-alias handling for Qwen variant requests. The rollout keeps the original three-model local client and its transforms separate. New clients are authenticated independently and have no unscoped fallback rule. Two logical providers share the same Moark HTTPS origin and the existing credential, not two independent upstream accounts. Limits and health are per provider; credential cooldown is shared by fingerprint.

| Application | Allowed endpoints |
| --- | --- |
| exhub, emacs | Chat |
| pi, aiderdesk | Chat and Responses |
| codex | Responses |
| claude | Messages |

Messages and Responses use conversion to OpenAI Chat. This is not native Anthropic or full Claude Code/Codex compatibility. Do not switch those clients without tool, stream and unsupported-content checks. Only Chat gets the imported reasoning effort overrides; conversion rejects those fields. Chat-only transforms and application headers do not apply to the original local client.

## Reproduce offline from private artifacts

Use the original single-provider baseline, **not** the already expanded production file. `migration/import_exhub.py` creates a private reference snapshot (read-only release RPC, requires permission). Place a JSON array of public Moark model IDs in `catalog.json` beside `reference.json`. Never put provider responses, keys or prompts in Git.

```sh
zig build -Doptimize=ReleaseSafe
python3 migration/verify.py migration/generated-9a
python3 migration/expand_moark.py migration/generated-9a /private/path/baseline.json migration/generated-next
python3 migration/verify_rollout.py migration/generated-next
```

The compiler checks all three route rows for each model, requiring matching source/destination identity, direct Moark origin, billing eligibility, safe headers and an unambiguous case-insensitive catalog match. It preserves the three previously tested wire spellings and maps other aliases to catalog spelling. It does not modify the live instance. Review `review.json` and all trust boundaries before deploying. Do not merge the unrestricted export or enable any held destination by default.

## Measured results and remaining gates

- 102 source IDs, 44 accepted, 58 held. 23 aliases produce 67 visible IDs per new client, **not** 67 independent models. Provider listing does not establish generation entitlement.
- 475 positive mock requests across seven clients plus denial tests. The separate full-config replay covers 306 route cases and 106 Chat bodies, not provider availability.
- `gateway.json` uses only the approved existing Moark credential. `billing-candidate.json` has token/request environment references and imported weights. It passed offline selection at 199999 and 200000 estimated tokens but is **not active**. The two additional provider keys require explicit authorization and validation. No other provider credentials were copied.
- The ExHub internal switch remains off. No client settings, public endpoints, ExHub launch configuration or legacy sidecar changes are part of this rollout.

Changing identities requires controlled replacement; back up the launcher, config and binary together. See the private Brain runbook for the installed service and rollback procedure.
