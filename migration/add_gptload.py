"""Build an offline candidate from the current gateway and a reviewed GPTLoad ID list.

Supply --base-url with the OpenAI-compatible upstream origin (HTTPS, or loopback
HTTP). An explicit --proxy is optional; otherwise direct transport is used.
Never hardcode private proxy endpoints in tracked scripts.
"""

import argparse
import copy
import json
import os
from pathlib import Path
from urllib.parse import urlparse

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


def candidate(original, catalog, base_url, proxy=None):
    parsed = urlparse(base_url)
    is_loopback = parsed.hostname in ("127.0.0.1", "localhost", "::1")
    if (
        parsed.scheme not in ("https", "http")
        or not parsed.hostname
        or parsed.username
        or parsed.password
        or parsed.query
        or parsed.fragment
        or not (parsed.scheme == "https" or is_loopback)
    ):
        raise ValueError("base_url must be HTTPS or loopback HTTP without credentials")
    base_url = base_url.rstrip("/")
    transport = dict(
        connect_timeout_ms=10000,
        request_timeout_ms=300000,
        idle_timeout_ms=120000,
        max_connections=32,
    )
    if proxy:
        proxy_parsed = urlparse(proxy)
        if (
            proxy_parsed.scheme not in ("http", "https")
            or not proxy_parsed.hostname
            or proxy_parsed.username
            or proxy_parsed.password
        ):
            raise ValueError("proxy must be an http(s) proxy URL without credentials")
        transport["proxy"] = proxy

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
            base_url=base_url,
            pool="gptload",
            models=models,
            transport=transport,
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
    parser.add_argument(
        "--base-url",
        required=True,
        help="OpenAI-compatible upstream base URL (HTTPS, or loopback HTTP)",
    )
    parser.add_argument(
        "--proxy", default=None, help="Optional explicit outbound HTTP(S) proxy URL"
    )
    args = parser.parse_args()
    os.umask(0o077)
    doc = candidate(
        json.loads(args.baseline.read_text()),
        json.loads(args.catalog.read_text()),
        args.base_url,
        args.proxy,
    )
    with args.output.open("x") as f:
        json.dump(doc, f, indent=2)
        f.write("\n")
