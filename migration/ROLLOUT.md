# Offline route migration workflows

This document explains how to build and verify candidate configurations **offline** from a reviewed route export and a single-provider baseline. It does not authorize, start, or modify any running service. Machine-specific deployment runbooks belong in private operator notes.

## 1. Export and review an existing route catalog

If you are migrating an existing ExHub installation, build a ReleaseSafe binary and export route metadata through ExHub's read-only release RPC (inspect `migration/export.exs` first):

```sh
zig build -Doptimize=ReleaseSafe
python3 migration/import_exhub.py \
  --exhub /path/to/exhub-checkout \
  --out /path/to/private/export-01
python3 migration/verify.py /path/to/private/export-01
```

`import_exhub.py` writes `gateway.json` (candidate), `reference.json` (raw route metadata), and `review.json` (unresolved decisions such as cross-provider credential routing) into a fresh private directory with mode `0700`. Always inspect `review.json`. Disable or re-map any route where the source credential would be sent to an unreviewed origin.

## 2. Expand a reviewed single-provider baseline

For a single OpenAI-compatible upstream whose origin is `https://api.moark.com/v1`, `migration/expand_moark.py` compiles a reviewed baseline plus a catalog of model IDs into isolated per-application client configurations:

1. Prepare a private directory containing `reference.json` (the snapshot from step 1, or a compatible `{"models": [...]}` snapshot) and `catalog.json` (a JSON array of public model ID strings from the upstream's model catalog).
2. Supply a single-provider baseline config with one provider named `moark` (`base_url: https://api.moark.com/v1`, `protocol: openai`, `convert: true`, `pool: moark`), one local client, and one credential pool. Do not use an already-expanded multi-client config.
3. Run the offline compiler and local mock replay:

```sh
zig build -Doptimize=ReleaseSafe
python3 migration/expand_moark.py \
  /path/to/private/export-dir \
  /path/to/private/baseline.json \
  /path/to/private/candidate-out
python3 migration/verify_rollout.py /path/to/private/candidate-out
```

The compiler writes `gateway.json` (primary candidate), `billing-candidate.json` (optional token/request billing split), and `review.json` (accepted and held model IDs), validating both configs with `llmproxy config validate`. `verify_rollout.py` runs the candidate against local HTTP mocks and synthetic tokens only; it never contacts the upstream.

The compiler keeps distinct client identities with explicit model and endpoint allowlists. Two logical providers sharing an upstream origin and credential pool still share credential cooldown state by credential fingerprint; limits and breakers remain per provider. Messages and Responses may use Chat conversion depending on upstream support — verify tool calls, streaming termination, and unsupported content with local mocks before enabling them for clients.

## 3. Add a reviewed secondary OpenAI-compatible provider

`migration/add_gptload.py` adds an additional provider named `gptload` (credential environment reference `env:GPTLOAD_API_KEY`) for clients named `aiderdesk` and `codex`, provided they exist in the baseline. Its reviewed model allowlist is `REVIEWED` in the script.

Because deployments use different upstream origins and network policies, **you must supply the origin explicitly**:

```sh
python3 migration/add_gptload.py \
  /path/to/private/baseline.json \
  /path/to/private/gpt-catalog.json \
  /path/to/private/gpt-candidate.json \
  --base-url https://your-upstream.example.com/v1 \
  --proxy http://127.0.0.1:8080   # optional; omit for direct HTTPS

python3 migration/verify_gptload.py \
  /path/to/private/baseline.json \
  /path/to/private/gpt-candidate.json \
  --proxy http://127.0.0.1:8080   # or 'none' to require direct transport
zig-out/bin/llmproxy config validate --config /path/to/private/gpt-candidate.json
```

`--base-url` must be HTTPS (or loopback HTTP for testing) without embedded credentials. Only models present in both `REVIEWED` and the supplied catalog are enabled; existing routes are left unchanged, and `verify_gptload.py` checks this against the built binary.

## 4. Staged promotion safety checklist

When you are ready to test a reviewed candidate against real services, do so under your own change process:

1. Back up the current launcher, configuration, and binary together in a private directory.
2. Validate the candidate offline (`config validate`) and in its service environment (`config check` with secrets injected by your secret manager).
3. Prefer starting a separate instance on an unused loopback port or private socket first; verify authenticated `/v1/models` and unauthenticated rejection (401).
4. Promote one noncritical client at a time. Never mirror or replay live generation requests for testing.
5. On wrong routing, credential exposure, lost accounting, or interrupted streams reported as success: stop promotion, restore clients to their previous configuration, and drain the new instance via its private `/admin/drain` socket.
