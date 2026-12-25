"""Build an offline candidate from the current gateway and a reviewed GPTLoad ID list."""

import argparse
import copy
import json
import os
from pathlib import Path

# Explicit opt-in: new upstream aliases, automation and image endpoints require review.
REVIEWED = {
    "gpt-reserve",
    "gpt-5.6-luna",
    "gpt-5.6-sol",
    "gpt-5.6-terra",
    "gpt-6-astra",
    "gpt-6-chat-thinking",
    "gpt-6-luna",
    "gpt-6-sol",
    "gpt-6.1-sol",
    "gpt-6.1-terra",
    "gpt-6.2-astra",
    "gpt-6.2-sol",
    "gpt-6.3-astra",
}
ACCESS = {"aiderdesk": ("chat", "responses"), "codex": ("responses",)}


def candidate(original, catalog):
    doc = copy.deepcopy(original)
    g = doc["gateway"]
    models = sorted(REVIEWED.intersection(catalog))
    if (
        not models
        or doc.get("include")
        or {p["name"] for p in g["providers"]} != {"moark", "moark-apps"}
    ):
        raise ValueError("expected standalone Moark baseline and reviewed models")
    occupied = {m for p in g["providers"] for m in p["models"]} | {
        a["name"] for a in g["aliases"]
    }
    if occupied.intersection(models) or any("*" in m for m in occupied):
        raise ValueError("ambiguous model routing")
    g["credential_pools"].append(
        dict(
            name="gptload",
            credentials=[dict(name="gptload", secret="env:GPTLOAD_API_KEY")],
        )
    )
    g["providers"].append(
        dict(
            name="gptload",
            protocol="openai",
            convert=False,
            base_url="https://your-upstream.example.com/v1",
            pool="gptload",
            models=models,
            transport=dict(
                proxy="http://127.0.0.1:7890",
                connect_timeout_ms=10000,
                request_timeout_ms=300000,
                idle_timeout_ms=120000,
                max_connections=32,
            ),
        )
    )
    for name, endpoints in ACCESS.items():
        (client,) = [c for c in g["clients"] if c["name"] == name]
        client["models"].extend(models)
        for ep in endpoints:
            g["routes"].append(
                dict(
                    name=f"gptload-{name}-{ep}",
                    provider="gptload",
                    client=name,
                    endpoint=ep,
                    model="gpt-*",
                )
            )
    return doc


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for arg in ["baseline", "catalog", "output"]:
        parser.add_argument(arg, type=Path)
    args = parser.parse_args()
    os.umask(0o077)
    doc = candidate(
        json.loads(args.baseline.read_text()), json.loads(args.catalog.read_text())
    )
    with args.output.open("x") as f:
        json.dump(doc, f, indent=2)
        f.write("\n")
