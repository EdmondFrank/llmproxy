# otpz application qualification

llmproxy 0.9.4, Zig 0.17.0, macOS arm64. The default Zig dependency pins
[the v0.9.0 milestone](https://github.com/EdmondFrank/otpz/commit/1b734e54904d6c7fe4d8ace4e03a400229f10309)
by Git revision and package hash. The inherited `otpz-0.1.0` hash prefix is
from the upstream package manifest, not a v0.9.0 release tag. A fresh fetch
matched the earlier local snapshot. No vendoring or `-Dotpz` override is
required. Debug and ReleaseSafe integration runs passed all 12 build steps.

## ReleaseSafe loopback re-benchmark

Local fixtures only, no provider traffic. Each wave reached its requested
peak. Wave p95 includes the mock's deliberate streaming delay.

| Configuration | Wave requests passed | Highest wave end p95 | Ledger rows |
| --- | ---: | ---: | ---: |
| System curl, 2 × 64 | 128/128 | 1,532 ms | 612 |
| System curl, embedded dashboard and access log, 4 × 128 | 512/512 | 1,546 ms | 996 |
| System curl, access log, 4 × 256 | 1,024/1,024 | 1,559 ms | 1,508 |
| Poll-capable curl 8.24.0, access log, 2 × 512 | 1,024/1,024 | 1,659 ms | 1,508 |

At 512 concurrency a clean-cache build with a temporary checksum-verified
libcurl started four workers with no unexpected exits, curl poll/perform errors
or descriptor rejections. All 32 cancellations finished within one second
(p95 0.79 ms). Idle RSS was 39.7 MiB. The earlier vendored run also passed
both waves (highest p95 1,603 ms, idle RSS 40.3 MiB). These short runs do
not establish a performance change or sustained production capacity.

The macOS system curl previously failed the high-FD gate on both the old
`f2e8952` dependency and this milestone. For 512 streams, use an installed
poll-capable libcurl and verify the linked library before qualification:

```sh
zig build -Doptimize=ReleaseSafe -Dcurl-prefix="$(brew --prefix curl)"
python3 bench/qualify.py --waves 2 --concurrency 512 --access-log
```

See [qualification requirements](../migration/QUALIFICATION.md) before deployment.
