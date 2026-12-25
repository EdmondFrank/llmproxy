# Contributing to llmproxy

Thanks for your interest in improving llmproxy. This guide covers development setup, local verification, and the architectural invariants that changes must preserve.

## Ground rules and safety

- **Never commit secrets or private data.** Do not commit API keys, client tokens, private keys, runtime configuration with real credentials, SQLite/WAL databases, access logs, or migration exports. Configuration files must use `env:NAME` references only, and tests must use local mocks with synthetic or dynamically generated credentials.
- **No unapproved external calls.** `zig build test` and CI must stay offline and local. Do **not** run `probe.py`, `tests/pi_smoke.py`, live ExHub export RPCs, or paid provider generations as part of routine testing. A real provider test requires explicit permission, an isolated temporary home and settings directory, a spare loopback port, and a funded test credential.
- **Do not touch running services.** Never use `killall`, `pkill llmproxy`, or blanket launchd restarts. Do not modify a user's VPN connections, global editor settings, or an installed service's configuration. Bind test listeners only to ephemeral loopback ports or Unix sockets in private `0700` temporary directories.
- **Keep private details out of tracked files.** Do not commit machine-specific absolute paths, private upstream endpoints, internal runbooks, or imported routes whose credential ownership has not been reviewed. Private operator notes and exports belong outside the repository (or in gitignored `0700` directories).
- **Never silently substitute pooled forwarding for direct mode.** Tests and benchmarks that claim to exercise direct provider generation must actually use direct routing.

## Development setup

Required tools:

- **Zig 0.17.0** (matching `.minimum_zig_version` in `build.zig.zon`).
- A C compiler, libc, and pthreads.
- `pkg-config`, PCRE2 (`libpcre2-8`), libevent 2.1, SQLite 3 (with JSON support), and libcurl development headers/libraries.
- **Python 3.11+** for tests and helper scripts.

Recommended development tools:

- `ruff` for Python linting (`pip install ruff` or `brew install ruff`).
- `jsonschema` (Python) for schema checks (`pip install jsonschema`).
- `node` for optional JavaScript/TypeScript integration tests (skipped automatically if unavailable).

On macOS:

```sh
brew install pcre2 libevent sqlite curl pkg-config ruff
```

Install Zig 0.17.0 from [ziglang.org](https://ziglang.org/download/) or a version manager such as `asdf` or `mise`.

### otpz dependency

`build.zig.zon` pins `otpz` by Git revision and content hash; the first build fetches it automatically. You can test against a sibling checkout with `zig build -Dotpz=../otpz`, but that override is for compatibility checks—do not silently change the release pin or hash in a pull request unless updating the dependency is the explicit purpose of the change.

## Build, test, and lint

Run from the repository root:

```sh
zig build
zig build test
zig build test -Doptimize=ReleaseSafe
zig fmt --check src build.zig build.zig.zon
ruff check tests migration bench test.py probe.py
git diff --check
```

Notes:

- `zig build test` runs local Python suites against temporary loopback mocks and synthetic tokens. It does **not** necessarily refresh `zig-out/bin/llmproxy`. For a focused Python run, build first and pass the binary explicitly:

  ```sh
  zig build -Doptimize=ReleaseSafe
  python3 tests/gateway.py zig-out/bin/llmproxy
  python3 tests/protocols.py zig-out/bin/llmproxy
  python3 tests/control.py zig-out/bin/llmproxy
  python3 tests/dashboard.py zig-out/bin/llmproxy
  ```

  The other suites wired into `zig build test` are `test.py` and `tests/pipeline.py` and `tests/integrations.py` (invoked as `python3 <suite> zig-out/bin/llmproxy`).
- `zig fmt` only the Zig files you touched, then re-run `zig fmt --check` as above. Formatting unrelated files creates noisy diffs.
- `git diff --check` ignores untracked files. Inspect new files separately before submitting.
- If you change configuration examples or `config/schema.json`, validate both with `jsonschema` and the CLI (offline, synthetic values only):

  ```sh
  zig-out/bin/llmproxy config validate --config config/example.json
  zig-out/bin/llmproxy config validate --config config/operations.json
  LLM_CLIENT_TOKEN="synthetic-client-$(date +%s%N)-0123456789abcdef" \
  GITEEAI_TOKEN_API_KEY="synthetic-token-$(date +%s%N)-0123456789abcdef" \
  GITEEAI_REQUEST_API_KEY="synthetic-req-$(date +%s%N)-0123456789abcdef" \
    zig-out/bin/llmproxy config check --config config/example.json
  ```

- For load-sensitive changes, build with `-Doptimize=ReleaseSafe` and run `python3 bench/qualify.py` on an idle machine with ample file descriptors. Never target an external or production service.

## Code areas and regression suites

| Area | Main files | Focused tests |
| --- | --- | --- |
| Independent dashboard, migration, auth | `src/dashboard.zig`, `src/dashboard/` | `tests/dashboard.py`, `docs/dashboard.md` browser checks |
| otpz lifecycle, HTTP framing, cancellation, VPN | `src/main.zig`, `src/io.c`, `src/transport.zig`, `src/wireguard.c` | `test.py`, `tests/pipeline.py` |
| Config, aliases, auth, policy, PII, reasoning | `src/config.zig`, `src/routing.zig`, `src/gateway.zig`, `src/policy.zig`, `src/redact.c`, `src/reasoning.zig` | `tests/gateway.py`, `tests/pipeline.py` |
| Request conversion, JSON/SSE output, persistence | `src/protocol.zig`, `src/exchange.zig`, `src/usage.c` | `tests/protocols.py` |
| Client wrappers, socket permissions, upstream TLS | `integrations/`, `src/io.c` | `tests/integrations.py` |
| Admission, health, reload, draining | `src/control.zig`, `src/admin.zig`, `src/admin.c` | `tests/control.py` |

## Architectural invariants

These invariants are load-bearing. Changes that weaken them need an explicit design discussion, not just passing tests.

1. **Blocking I/O stays off the `otpz` scheduler.** Worker threads own their libcurl multi loops and sockets. Preserve bounded memory, pause/resume backpressure, cancellation, and cleanup. Keep C declarations, Zig `extern`/`export` signatures, and allocation lifetimes aligned across the ABI.
2. **Never replay a dispatched generation automatically.** A clean HTTP EOF is not an SSE terminal event. Require the protocol-specific completion marker (such as `data: [DONE]` for Chat) even when usage persistence is disabled. Interrupted or malformed streams must not publish successful accounting or reasoning-cache entries. Keep native non-streaming observation best-effort.
3. **Authenticate before dispatch and isolate credentials.** Never pass client authorization headers through as provider credentials; rebuild provider auth from configured `env:` secrets. Resolve `requested_model` separately from the normalized target model, never balance across distinct policy groups, and namespace cached reasoning by client, provider, and model.
4. **Fail closed on network exposure.** Loopback (`127.0.0.1`) is the default bind. WireGuard is opt-in and must fail closed on service identity, interface, address, or `/24` subnet mismatch—never fall back to wildcard binding. Keep management on the `0600` owner-private Unix socket, and test listener changes without disrupting the host's VPN.
5. **Configuration changes are end-to-end.** A new or changed config field spans the typed parser, semantic validation, `config/schema.json`, examples in `config/`, and user-facing docs (`README.md`, `GUIDE.md`, `DESIGN.md`). Verify offline `config validate` and synthetic-key `config check`. Invalid reloads must preserve active requests and the previous snapshot. Listener, database path, and client/provider identity changes require compatibility checks (`409` staged restart) in `src/admin.zig`.

## Pull request checklist

- [ ] The change is focused and explains *why* it is needed, not just what changed.
- [ ] Regression tests cover new behavior and edge cases (malformed streams, disconnects, auth failures, reload rejection, or limits as applicable), using local mocks and synthetic credentials.
- [ ] `zig build test` and `zig build test -Doptimize=ReleaseSafe` pass.
- [ ] `zig fmt --check src build.zig build.zig.zon`, `ruff check ...`, and `git diff --check` pass, and new untracked files are clean.
- [ ] Config changes update `config/schema.json`, relevant examples, and docs together.
- [ ] User-facing behavior changes are reflected in `README.md`, `GUIDE.md`, `DESIGN.md`, or `SECURITY.md` as appropriate.
- [ ] No secrets, private endpoints, local paths, logs, databases, or generated migration snapshots are included.

## Reporting issues

- **Security vulnerabilities:** Follow [SECURITY.md](SECURITY.md). Do **not** open a public issue with exploit details or secrets.
- **Bugs and feature requests:** Open a GitHub issue with the affected version or commit, OS, a minimal reproduction using loopback mocks and synthetic credentials, and expected vs. actual behavior. Redact tokens, private hostnames, and personal paths, and do not paste raw request/response bodies containing private prompts.
