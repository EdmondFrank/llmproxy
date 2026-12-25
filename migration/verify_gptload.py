"""Check every reviewed model and compare all pre-existing model routes offline."""

import json
import subprocess
import sys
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


def verify(old, new):
    baseline = json.loads(old.read_text())
    doc = json.loads(new.read_text())
    g = doc["gateway"]
    models = g["providers"][-1]["models"]
    assert doc == candidate(baseline, models) and set(models) <= REVIEWED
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
    verify(*map(Path, sys.argv[1:]))
