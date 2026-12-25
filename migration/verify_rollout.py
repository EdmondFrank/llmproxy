"""Replay the standalone rollout against loopback, with disposable keys only."""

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

from expand_moark import APPS, BASE, ROOT, ORIGIN
from verify import PATHS

BIN = ROOT / "zig-out/bin/llmproxy"


class Mock(http.server.BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        content = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.server.calls.put((self.path, self.headers, content))
        result = json.dumps(
            dict(
                choices=[
                    dict(
                        index=0,
                        finish_reason="stop",
                        message=dict(role="assistant", content="OK"),
                    )
                ],
                usage=dict(prompt_tokens=5, completion_tokens=1),
            )
        ).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(result)))
        self.end_headers()
        self.wfile.write(result)


def verify(folder, server, root):
    review = json.loads((folder / "review.json").read_text())
    models = review["accepted"]
    cfg = json.loads((folder / "gateway.json").read_text())["gateway"]
    for p in cfg["providers"]:
        assert p["base_url"] == ORIGIN and not p["transport"].get("proxy")
        p["base_url"] = f"http://127.0.0.1:{server.server_port}/{p['name']}/v1"
    env = {"MOARK_API_KEY": secrets.token_urlsafe(32)}
    keys = {}
    for c in cfg["clients"]:
        env[c["secret"].removeprefix("env:")] = keys[c["name"]] = secrets.token_urlsafe(
            32
        )
    sock = str(root / "api.sock")
    f = root / "test.json"
    f.write_text(
        json.dumps(dict(version=1, server=dict(unix_socket=sock), gateway=cfg))
    )

    def request(client, ep=None, model="qwen3.6-flash", status=200):
        with socket.socket(socket.AF_UNIX) as s:
            s.settimeout(4)
            s.connect(sock)
            conn = http.client.HTTPConnection("localhost")
            conn.sock = s
            headers = {
                "Authorization": "Bearer " + keys[client],
                "Content-Type": "application/json",
            }
            if ep is None:
                conn.request("GET", "/v1/models", headers=headers)
            else:
                body = (
                    dict(model=model, input="ok")
                    if ep == "responses"
                    else dict(
                        model=model,
                        messages=[dict(role="user", content="ok")],
                        max_tokens=32,
                    )
                )
                conn.request("POST", "/v1/" + PATHS[ep], json.dumps(body), headers)
            with conn.getresponse() as res:
                raw = res.read()
                assert res.status == status, (client, ep, model, res.status, status)
                if status != 200:
                    assert server.calls.empty()
                    return
                if ep is None:
                    return {m["id"] for m in json.loads(raw)["data"]}
                assert b"OK" in raw
                path, h, posted = server.calls.get(timeout=1)
                provider = "moark" if client == "local" else "moark-apps"
                assert path == f"/{provider}/v1/chat/completions"
                assert h.get("Authorization") == "Bearer " + env[
                    "MOARK_API_KEY"
                ] and not h.get("x-api-key")
                assert (h.get("x-failover-enabled") == "true") == (client != "local")
                if model == "kimi-k3.2-flash":
                    assert posted["temperature"] == 1
                return posted

    proc = subprocess.Popen(
        [BIN, "serve", "--config", f], env=env, stderr=subprocess.PIPE
    )
    try:
        assert b"application llmproxy started" in proc.stderr.readline()
        checked = 0
        for client, eps in dict(local=["chat", "responses"], **APPS).items():
            names = BASE if client == "local" else models.keys() | set(models.values())
            assert request(client) == names
            for ep in PATHS:
                if ep not in eps:
                    request(client, ep, status=404)
                    continue
                for name in names:
                    assert request(client, ep, name)["model"] == models.get(name, name)
                    checked += 1
        for denied in review["excluded"]:
            request("exhub", "chat", denied, 403)
        request("local", "chat", "kimi-k3", 403)
        if "qwen3.5-flash" in models:
            posted = request("exhub", "chat", "qwen3.5-flash--no-think")
            assert (
                posted["model"] == models["qwen3.5-flash"]
                and not posted["chat_template_kwargs"]["enable_thinking"]
            )
        print(
            "checked",
            checked,
            "routes;",
            len(keys),
            "clients;",
            len(review["excluded"]),
            "denied models",
        )
    finally:
        if proc.poll() is None:
            proc.terminate()
        proc.wait(10)
    billing = folder / "billing-candidate.json"
    for tokens, expected in [(199999, "token"), (200000, "request")]:
        result = subprocess.check_output(
            [
                BIN,
                "routes",
                "explain",
                "--config",
                billing,
                "--client",
                "exhub",
                "--model",
                "qwen3.6-flash",
                "--tokens",
                str(tokens),
            ],
            env={},
        )
        assert json.loads(result)["credential"] == expected


if __name__ == "__main__":
    with (
        tempfile.TemporaryDirectory(dir="/tmp") as tmp,
        http.server.HTTPServer(("127.0.0.1", 0), Mock) as server,
    ):
        server.calls = queue.Queue()
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            verify(Path(sys.argv[1]), server, Path(tmp))
        finally:
            server.shutdown()
