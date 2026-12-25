"""Compile a reviewed, isolated Moark rollout from a sanitized ExHub snapshot.

Offline: supply catalog.json as a JSON array of IDs from the Moark model list.
Never modify the live service or read secrets. Refuse to merge into a changed baseline.
"""

import argparse
import copy
import json
import os
from pathlib import Path
import subprocess
import tempfile

ROOT = Path(__file__).resolve().parents[1]
ORIGIN = "https://api.moark.com/v1"
APPS = {
    "exhub": ["chat"],
    "pi": ["chat", "responses"],
    "emacs": ["chat"],
    "aiderdesk": ["chat", "responses"],
    "codex": ["responses"],
    "claude": ["messages"],
}
BASE = {"qwen3.6-flash", "qwen3.8-flash", "hy4-flash"}


def compile_rollout(baseline, snapshot, catalog, billing=False):
    doc = copy.deepcopy(baseline)
    g = doc["gateway"]
    (provider,) = g["providers"]
    (local,) = g["clients"]
    (pool,) = g["credential_pools"]
    if (
        doc.get("include")
        or provider["name"] != "moark"
        or provider["base_url"] != ORIGIN
        or provider["protocol"] != "openai"
        or not provider.get("convert")
        or provider["pool"] != "moark"
        or provider["transport"].get("proxy")
        or pool["name"] != "moark"
        or local["name"] != "local"
        or set(local["models"]) != BASE
        or set(provider["models"]) != BASE
        or g.get("aliases")
        or any(r["provider"] != "moark" for r in g["routes"])
    ):
        raise ValueError("expected the original standalone Moark baseline")
    # Keep existing clients on their original provider, policy and credential.
    for route in g["routes"]:
        route["client"] = "local"
    for rule in g["transforms"]:
        rule["provider"] = "moark"
    catalog_ids = {}
    for name in catalog:
        catalog_ids.setdefault(name.lower(), set()).add(name)
    groups = {}
    for row in snapshot["routes"]:
        by_ep = groups.setdefault(row["model"], {})
        if row["endpoint"] in by_ep:
            raise ValueError("duplicate route")
        by_ep[row["endpoint"]] = row
    accepted = {}
    excluded = {}
    for name, rows in groups.items():
        if set(rows) != {"chat", "responses", "messages"} or any(
            r["source"] != "giteeai"
            or r["provider"] != "giteeai"
            or r["base_url"] != ORIGIN
            or r["use_proxy"]
            or r["omitted_headers"]
            or not r["pool"]
            for r in rows.values()
        ):
            excluded[name] = "destination, policy, proxy or credential review"
            continue
        target = rows["chat"]["target"]
        if any(r["target"] != target for r in rows.values()):
            raise ValueError("inconsistent target")
        matches = catalog_ids.get(target.lower(), set())
        if len(matches) != 1:
            excluded[name] = "absent or ambiguous provider model"
            continue
        canonical = next(iter(matches))
        # Keep the three already qualified wire spellings and Qwen variant semantics.
        accepted[name] = target if name in BASE else canonical
    if not BASE.issubset(accepted) or len(set(accepted.values())) != len(accepted):
        raise ValueError("missing baseline or collision")
    targets = sorted(accepted.values())
    g["aliases"] = [
        dict(name=k, model=v) for k, v in sorted(accepted.items()) if k != v
    ]
    g["providers"].append(dict(provider, name="moark-apps", models=targets))
    if billing:
        weights = snapshot["weights"]
        g["providers"][-1]["pool"] = "moark-billing"
        g["credential_pools"].append(
            dict(
                name="moark-billing",
                strategy="minimum_cost",
                credentials=[
                    dict(
                        name=k,
                        secret="env:GITEEAI_" + k.upper() + "_API_KEY",
                        billing=k,
                        weight=weights[k],
                    )
                    for k in ("token", "request")
                ],
            )
        )
    for client, endpoints in APPS.items():
        g["clients"].append(
            dict(
                name=client,
                secret="env:LLMPROXY_" + client.upper() + "_TOKEN",
                models=targets,
            )
        )
        for ep in endpoints:
            g["routes"].append(
                dict(
                    name=client + "-" + ep,
                    provider="moark-apps",
                    client=client,
                    endpoint=ep,
                )
            )
    for rule in json.loads((ROOT / "config/exhub-transforms.json").read_text())[
        "transforms"
    ]:
        if "model" in rule:
            if rule["model"] not in accepted:
                continue
            rule["model"] = accepted[rule["model"]]
        g["transforms"].append(dict(rule, provider="moark-apps"))
    # All application endpoints use Chat on the wire. Use the upstream Chat
    # headers, not client-supplied ones or Anthropic provider credentials.
    for i, (name, target) in enumerate(sorted(accepted.items())):
        row = groups[name]["chat"]
        for h in row["headers"]:
            if not (
                (h["name"] == "x-failover-enabled" and h["value"] in ("true", "false"))
                or (
                    h["name"] in ("x-package", "x-package-id")
                    and h["value"].isascii()
                    and h["value"].isdigit()
                    and len(h["value"]) <= 12
                )
            ):
                raise ValueError("unreviewed header")
        if row["headers"]:
            g["transforms"].append(
                dict(
                    name=f"headers-{i}",
                    provider="moark-apps",
                    model=target,
                    headers=row["headers"],
                )
            )
        if row["effort"]:
            if row["effort"] not in ("low", "medium", "high", "xhigh"):
                raise ValueError("unreviewed effort")
            g["transforms"].append(
                dict(
                    name=f"effort-{i}",
                    provider="moark-apps",
                    model=target,
                    endpoint="chat",
                    set=[dict(name="reasoning_effort", value=row["effort"])],
                )
            )
    # Reviewed standalone addition: not derived from a legacy credential mapping.
    flash = "kimi-k3.2-flash"
    if catalog_ids.get(flash) == {flash} and flash not in groups:
        if flash in targets:
            raise ValueError("conflicting Kimi target")
        accepted[flash] = flash
        # The application provider and its clients share this list; local does not.
        targets.append(flash)
        g["transforms"].append(
            dict(
                name="kimi-32-flash",
                provider="moark-apps",
                model=flash,
                restore_reasoning=True,
                set=[dict(name="temperature", value=1)],
                headers=[dict(name="x-failover-enabled", value="true")],
            )
        )
    return doc, dict(accepted=accepted, excluded=excluded)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("snapshot", type=Path)
    p.add_argument("baseline", type=Path)
    p.add_argument("out", type=Path)
    args = p.parse_args()
    os.umask(0o077)
    if args.out.exists():
        p.error("Use a new output directory")
    data = json.loads((args.snapshot / "reference.json").read_text())
    catalog = json.loads((args.snapshot / "catalog.json").read_text())
    with tempfile.TemporaryDirectory(dir=args.out.parent) as tmp:
        root = Path(tmp)
        for billing in (False, True):
            doc, review = compile_rollout(
                json.loads(args.baseline.read_text()), data, catalog, billing
            )
            dest = root / ("billing-candidate.json" if billing else "gateway.json")
            dest.write_text(json.dumps(doc, indent=2) + "\n")
            subprocess.run(
                [ROOT / "zig-out/bin/llmproxy", "config", "validate", "--config", dest],
                check=True,
                env={},
            )
        (root / "review.json").write_text(json.dumps(review, indent=2) + "\n")
        root.rename(args.out)
    print(
        "accepted",
        len(review["accepted"]),
        "held",
        len(review["excluded"]),
        "aliases",
        len(doc["gateway"]["aliases"]),
    )


if __name__ == "__main__":
    main()
