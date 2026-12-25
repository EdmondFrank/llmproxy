# AGENTS.md — llmproxy

## Scope and safety

Work from the root of **this standalone Zig repository**. Inspect `git status --short` first and preserve uncommitted work. Do not stage, commit, tag, push, deploy, restart services or change live routing without explicit authorization. A local build does not update an installed binary.

- Use temporary private directories and synthetic secrets for tests. Keep tokens out of source, command arguments, logs, fixtures, screenshots and Markdown. Configuration contains `env:NAME` references only. Do not inspect full process environments.
- `zig build test` uses local fixtures. Do not run `probe.py`, `tests/pi_smoke.py`, live ExHub export RPCs or paid generations by default. A real Pi test needs explicit permission, isolated settings, a spare port and a funded test credential. Never silently substitute pooled forwarding for direct mode.
- Do not touch a user's running services, VPN connections or permanent client configuration. Never use `killall`, `pkill llmproxy`, or a blanket launchd restart. Use private temporary sockets or ephemeral ports, not listeners belonging to an installed instance.
- Keep generated migration snapshots, local runtime configs, SQLite/WAL files, private keys, logs and build outputs out of Git. Do not publish imported routes until credential ownership has been reviewed. Keep machine-specific paths, private upstream endpoints and local runbooks out of tracked files.

## Build and test

Use Zig 0.17, Python 3, pkg-config, PCRE2, SQLite and libcurl. Prefer the pinned otpz dependency in `build.zig.zon`. The sibling override is for compatibility checks, not a silent change to the release dependency.

```sh
zig build
zig build test
zig build test -Doptimize=ReleaseSafe
zig build test -Dotpz=../otpz  # optional, requires a sibling checkout
zig fmt --check src build.zig build.zig.zon
ruff check tests migration bench test.py probe.py
git diff --check
```

For a focused run build first, then pass the binary to the matching Python suite, e.g. `python3 tests/protocols.py zig-out/bin/llmproxy`. `zig build test` alone need not refresh `zig-out/bin`. Format only touched files. Check new untracked files separately; `git diff` omits them.

| Change area | Start here | Regression coverage |
| --- | --- | --- |
| Independent dashboard, migration, auth | `src/dashboard.zig`, `src/dashboard/` | `tests/dashboard.py`, [browser checks](docs/dashboard.md) |
| otpz lifecycle, HTTP framing, cancellation, VPN | `src/main.zig`, `src/io.c`, `src/transport.zig`, `src/wireguard.c` | `test.py`, `tests/pipeline.py` |
| Config, aliases, auth, policy, PII, reasoning | `src/config.zig`, `src/routing.zig`, `src/gateway.zig`, `src/policy.zig`, `src/redact.c`, `src/reasoning.zig` | `tests/gateway.py`, `tests/pipeline.py` |
| Request conversion, JSON/SSE output, persistence | `src/protocol.zig`, `src/exchange.zig`, `src/usage.c` | `tests/protocols.py` |
| Client wrappers, socket permissions, upstream TLS | `integrations/`, `src/io.c` | `tests/integrations.py` |
| Admission, health, reload, draining | `src/control.zig`, `src/admin.zig`, `src/admin.c` | `tests/control.py` |

For load-sensitive changes, use a ReleaseSafe build and `python3 bench/qualify.py` on an idle host with ample file descriptors. `--waves 120` is a long, resource-intensive local run. Never target an external or production service with benchmarks. If a private export is already available, `python3 migration/verify.py PRIVATE_EXPORT_DIR` replays it against local mocks. See [qualification gates](migration/QUALIFICATION.md) for coverage and known limits.

## Invariants to preserve

1. Keep blocking network work off the otpz scheduler. Worker threads own their libcurl multi loops and sockets. Preserve bounded memory, pause/resume, cancellation and cleanup. Match C declarations, Zig `extern`/`export` signatures and allocation lifetimes across the ABI.
2. Never replay a dispatched generation automatically. A clean HTTP EOF is not an SSE terminal event. Require protocol-specific completion even without a ledger. Interrupted streams must not publish successful accounting or reasoning. Keep native non-streaming observation best-effort.
3. Authenticate before dispatch and never pass client authorization through as provider credentials. Resolve `requested_model` separately from the normalized target. Do not balance across distinct policy groups. Keep reasoning namespaced by client, provider and model.
4. Loopback is the default. WireGuard is opt-in and must fail closed on identity, address, subnet or interface mismatch. Never fall back to wildcard binding. Keep management on the owner-private Unix socket. Test listener changes without disconnecting the user's VPN.
5. Config changes span the typed parser, semantic checks, `config/schema.json`, examples and documentation. Check offline `config validate` and synthetic-key `config check`. Preserve active requests and the old snapshot on invalid reload. Listener, database and identity changes need compatibility checks in `src/admin.zig`.

Read [GUIDE.md](GUIDE.md) for client setup and [DESIGN.md](DESIGN.md) for behavior. Deployment-specific runbooks and machine-specific operations belong in private operator notes, not in tracked configuration.
