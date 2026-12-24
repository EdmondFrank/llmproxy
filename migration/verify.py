"""Offline differential replay. Only the temporary gateway sees synthetic secrets."""

import http.client
import http.server
import json
from pathlib import Path
import queue
import secrets
import socket
import subprocess
import sys
import tempfile
import threading
import time
from collections import Counter

BIN = Path(__file__).resolve().parents[1] / "zig-out/bin/llmproxy"
PATHS = {"chat": "chat/completions", "responses": "responses", "messages": "messages"}


class Mock(http.server.BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.server.calls.put((self.path, self.headers, data))
        self.send_response(200)
        self.send_header("Content-Length", "2")
        self.end_headers()
        self.wfile.write(b"{}")


def replay(src, tmp, server):
    cfg = json.loads((src / "gateway.json").read_text())
    ref = json.loads((src / "reference.json").read_text())
    reviews = json.loads((src / "review.json").read_text())
    sock = str(tmp / "gateway.sock")
    g = cfg["gateway"]
    providers = {p["name"]: p for p in g["providers"]}
    origins = {}
    for name, p in providers.items():
        origins[name] = (p["base_url"], p["transport"].pop("proxy", None))
        p["base_url"] = f"http://127.0.0.1:{server.server_port}/{name}/v1"
    file = tmp / "config.json"
    file.write_text(
        json.dumps(dict(version=1, server=dict(unix_socket=sock), gateway=g))
    )
    env = {"LLM_CLIENT_TOKEN": secrets.token_hex(24)}
    for pool in g["credential_pools"]:
        for c in pool["credentials"]:
            env[c["secret"].removeprefix("env:")] = secrets.token_hex(24)

    def post(endpoint, data, auth=True):
        with socket.socket(socket.AF_UNIX) as s:
            s.settimeout(5)
            s.connect(sock)
            conn = http.client.HTTPConnection("localhost")
            conn.sock = s
            headers = {"Content-Type": "application/json"}
            if auth:
                headers["Authorization"] = "Bearer " + env["LLM_CLIENT_TOKEN"]
            conn.request("POST", "/v1/" + PATHS[endpoint], json.dumps(data), headers)
            with conn.getresponse() as response:
                response.read()
                return response.status

    errors = Counter()

    def problem(category, model):
        errors[category] += 1
        if errors[category] <= 2:
            print(category, model)

    def run():
        for row in ref["routes"]:
            model, ep = row["model"], row["endpoint"]
            data = (
                dict(
                    model=model,
                    messages=[dict(role="user", content="OK")],
                    max_tokens=16,
                )
                if ep != "responses"
                else dict(model=model, input="OK")
            )
            status = post(ep, data)
            if status != 200:
                problem(f"{ep}-{status}", model)
                continue
            path, h, body = server.calls.get(timeout=2)
            name = path.split("/")[1]
            p = providers[name]
            owner = row["provider"]
            group = (
                owner
                + ("-anthropic" if row["protocol"] == "anthropic" else "")
                + ("-proxy" if row["use_proxy"] else "")
                + ("-billing" if row["pool"] else "")
            )
            if (
                path != f"/{group}/v1/{PATHS[ep]}"
                or p["protocol"] != row["protocol"]
                or origins[name]
                != (row["base_url"], ref["proxy"] if row["use_proxy"] else None)
            ):
                problem("route", model)
            if body.get("model") != row["target"]:
                problem("alias", model)
            expected = {x["name"].lower(): x["value"] for x in row["headers"]}
            if {
                k.lower(): v
                for k, v in h.items()
                if k.lower() in ("x-package", "x-package-id", "x-failover-enabled")
            } != expected:
                problem("headers", model)
            key = "MINIMAX" if owner == "minimaxi" else owner.upper()
            if row["pool"]:
                key += "_" + "TOKEN"
            token = env.get(key + "_API_KEY")
            if not token or (h.get("Authorization"), h.get("X-Api-Key")) != (
                (None, token) if ep == "messages" else ("Bearer " + token, None)
            ):
                problem("credential-" + ep, model)
        for f in ref["fixtures"]:
            model = f["input"]["model"]
            status = post("chat", f["input"])
            if status != 200:
                problem(f"fixture-{status}", model)
                continue
            actual = server.calls.get(timeout=2)[2]
            expected = f["expected"]
            if actual != expected:
                problem(
                    "body:"
                    + ",".join(
                        sorted(
                            k
                            for k in actual.keys() | expected.keys()
                            if actual.get(k) != expected.get(k)
                        )
                    ),
                    model,
                )
        if (
            post("chat", ref["fixtures"][0]["input"], False) != 401
            or post("chat", dict(model="not-in-catalog", messages=[])) not in (403, 404)
            or not server.calls.empty()
        ):
            problem("access", "negative")
        print(
            "routes",
            len(ref["routes"]),
            "fixtures",
            len(ref["fixtures"]),
            "reviews",
            len(reviews),
            "mismatches",
            dict(errors),
        )

    proc = subprocess.Popen([BIN, "serve", "--config", file], env=env)
    try:
        for _ in range(200):
            if Path(sock).exists():
                break
            time.sleep(0.01)
        run()
    finally:
        proc.terminate()
        proc.wait(10)
    return int(bool(errors))


if __name__ == "__main__":
    with (
        tempfile.TemporaryDirectory(dir="/tmp") as root,
        http.server.HTTPServer(("127.0.0.1", 0), Mock) as server,
    ):
        server.calls = queue.Queue()
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            sys.exit(replay(Path(sys.argv[1]), Path(root), server))
        finally:
            server.shutdown()
