"""Compile the live ExHub catalog into a private, offline migration candidate."""

import argparse
import base64
import json
import os
from pathlib import Path
import subprocess
import tempfile

ROOT = Path(__file__).resolve().parents[1]


def snapshot(exhub):
    release = exhub / "_build/prod/rel/exhub/bin/exhub"
    # Fixed, inspectable RPC expression. Never dump release environment or raw logs.
    result = subprocess.run(
        [release, "rpc", (ROOT / "migration/export.exs").read_text()],
        cwd=exhub,
        capture_output=True,
        timeout=45,
    )
    lines = [
        line
        for line in result.stdout.splitlines()
        if line.startswith(b"LLMPROXY_EXPORT:")
    ]
    if result.returncode or len(lines) != 1:
        raise RuntimeError("Read-only ExHub metadata export failed")
    return json.loads(base64.b64decode(lines[0].split(b":", 1)[1], validate=True))


def compile_config(data):
    providers = {}
    routes = []
    aliases = {}
    pools = {}
    warnings = []
    transforms = json.loads((ROOT / "config/exhub-transforms.json").read_text())[
        "transforms"
    ]
    weights = data["weights"]
    for i, row in enumerate(data["routes"]):
        model = row["model"]
        target = row["target"]
        endpoint = row["endpoint"]
        name = row["provider"]
        if name not in {
            "giteeai",
            "gptload",
            "minimaxi",
            "amd",
            "bai",
            "orcarouter",
            "nvidia",
            "openrouter",
            "runinfra",
            "kimi",
            "mimo",
            "kiro",
        }:
            raise ValueError("unrecognized upstream")
        if target != model:
            aliases[model] = target
        group = (
            name
            + ("-anthropic" if row["protocol"] == "anthropic" else "")
            + ("-proxy" if row["use_proxy"] else "")
            + ("-billing" if row["pool"] else "")
        )
        pool = "giteeai-billing" if row["pool"] else name
        if row["pool"]:
            pools[pool] = dict(
                name=pool,
                strategy="minimum_cost",
                credentials=[
                    dict(
                        name="token",
                        secret="env:GITEEAI_TOKEN_API_KEY",
                        billing="token",
                        weight=weights["token"],
                    ),
                    dict(
                        name="request",
                        secret="env:GITEEAI_REQUEST_API_KEY",
                        billing="request",
                        weight=weights["request"],
                    ),
                ],
            )
        else:
            key = "MINIMAX" if name == "minimaxi" else name.upper()
            pools[pool] = dict(
                name=pool,
                credentials=[dict(name="default", secret=f"env:{key}_API_KEY")],
            )
        transport = dict(
            connect_timeout_ms=data["timeout"], idle_timeout_ms=data["timeout"]
        )
        if row["use_proxy"]:
            if not data["proxy"]:
                raise ValueError(
                    "Nonlocal or credentialed egress proxy: configure explicitly, not exporting"
                )
            transport["proxy"] = data["proxy"]
        spec = dict(
            name=group,
            protocol=row["protocol"],
            base_url=row["base_url"],
            models=[],
            pool=pool,
            transport=transport,
        )
        p = providers.setdefault(group, spec)
        if p["base_url"] != spec["base_url"]:
            raise ValueError("ambiguous upstream origin")
        if target not in p["models"]:
            p["models"].append(target)
        routes.append(
            dict(
                name=f"{endpoint}-{i}",
                requested_model=model,
                model=target,
                endpoint=endpoint,
                provider=group,
            )
        )
        rule = dict(
            name=f"runtime-{i}", model=target, provider=group, endpoint=endpoint
        )
        if row["omitted_headers"]:
            raise ValueError("Header not on migration allowlist; review settings first")
        if row["headers"]:
            rule["headers"] = row["headers"]
        if row["effort"]:
            if row["effort"] not in (
                "none",
                "minimal",
                "low",
                "medium",
                "high",
                "xhigh",
                "max",
            ):
                raise ValueError("unsupported reasoning effort")
            rule["set"] = [dict(name="reasoning_effort", value=row["effort"])]
        if "headers" in rule or "set" in rule:
            transforms.append(rule)
        if row["source"] not in (name, "default"):
            warnings.append(
                dict(
                    endpoint=endpoint,
                    model=model,
                    source=row["source"],
                    target=name,
                    reason="use destination credentials, not source credentials",
                )
            )
    gateway = dict(
        providers=list(providers.values()),
        routes=routes,
        aliases=[dict(name=k, model=v) for k, v in sorted(aliases.items())],
        credential_pools=list(pools.values()),
        clients=[
            dict(
                name="qualification",
                secret="env:LLM_CLIENT_TOKEN",
                models=sorted({r["model"] for r in routes}),
            )
        ],
        transforms=transforms,
    )
    return dict(version=1, server=dict(http_port=19080), gateway=gateway), warnings


def save(path, data):
    with path.open("x") as out:
        json.dump(data, out, indent=2)
        out.write("\n")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--exhub", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--binary", type=Path, default=ROOT / "zig-out/bin/llmproxy")
    args = parser.parse_args()
    os.umask(0o077)
    if args.out.exists():
        parser.error("Choose a new private output directory")
    data = snapshot(args.exhub.resolve())
    candidate, warnings = compile_config(data)
    with tempfile.TemporaryDirectory(dir=args.out.parent) as tmp:
        root = Path(tmp)
        save(root / "gateway.json", candidate)
        save(root / "reference.json", data)
        save(root / "review.json", warnings)
        subprocess.run(
            [args.binary, "config", "validate", "--config", root / "gateway.json"],
            check=True,
            env={},
        )
        root.rename(args.out)
    print(
        json.dumps(
            dict(
                models=len(data["models"]),
                routes=len(data["routes"]),
                aliases=len(candidate["gateway"]["aliases"]),
                groups=len(candidate["gateway"]["providers"]),
                credential_reviews=len(warnings),
            )
        )
    )


if __name__ == "__main__":
    main()
