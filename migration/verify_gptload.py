"""Check every reviewed model and compare all pre-existing model routes offline."""

import argparse
import json
import subprocess
from pathlib import Path
from add_gptload import ACCESS, REVIEWED, candidate

BIN = Path(__file__).resolve().parents[1] / "zig-out/bin/llmproxy"


def route(path, client, ep, model):
    p = subprocess.run(
        [
            BIN,
            "routes",
            "explain",
            "--config",
            path,
            "--client",
            client,
            "--endpoint",
            ep,
            "--model",
            model,
        ],
        capture_output=True,
        env={},
    )
    if p.returncode:
        assert p.returncode == 2 and (
            b"Forbidden" in p.stderr or b"NoRoute" in p.stderr
        ), p.stderr[:120]
        return None
    return json.loads(p.stdout)["provider"]


def verify(old, new, base_url=None, proxy=None):
    baseline = json.loads(old.read_text())
    doc = json.loads(new.read_text())
    g = doc["gateway"]
    providers = [p for p in g["providers"] if p["name"] == "gptload"]
    assert len(providers) == 1, "expected exactly one gptload provider"
    models = providers[0]["models"]
    expected_base = base_url if base_url is not None else providers[0]["base_url"]
    if proxy == "none":
        expected_proxy = None
    elif proxy is None:
        expected_proxy = providers[0].get("transport", {}).get("proxy")
    else:
        expected_proxy = proxy
    assert doc == candidate(
        baseline, models, expected_base, expected_proxy
    ) and set(models) <= REVIEWED
    checked = 0
    for client in baseline["gateway"]["clients"]:
        name = client["name"]
        for ep in ["chat", "responses", "messages"]:
            for model in models:
                assert route(new, name, ep, model) == (
                    "gptload" if ep in ACCESS.get(name, ()) else None
                ), (name, ep, model)
                checked += 1
        for r in baseline["gateway"]["routes"]:
            if r["client"] != name:
                continue
            for model in client["models"]:
                assert route(new, name, r["endpoint"], model) == r["provider"]
                checked += 1
    print("verified", len(models), "GPTLoad models;", checked, "route checks")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("old", type=Path)
    parser.add_argument("new", type=Path)
    parser.add_argument(
        "--base-url",
        help="Upstream base URL (defaults to the candidate's gptload provider base_url)",
    )
    parser.add_argument(
        "--proxy",
        default=None,
        help="Expected proxy URL (defaults to candidate's proxy; pass 'none' to require none)",
    )
    args = parser.parse_args()
    verify(args.old, args.new, args.base_url, args.proxy)
