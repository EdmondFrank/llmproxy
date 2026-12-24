"""HTTP pipeline tests using only local fixtures and disposable credentials."""

import concurrent.futures
import http.client
import http.server
import json
from pathlib import Path
import secrets
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest

BIN = Path(sys.argv.pop(1)).resolve()
ROOT = Path(__file__).resolve().parents[1]
ENV = {k: secrets.token_urlsafe(32) for k in ("CLIENT", "SECOND", "PROVIDER")}
ENV["NO_PROXY"] = "*"
entered = threading.Event()
release = threading.Event()


class Fixture(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if body.get("hold"):
            entered.set()
            release.wait(2)
        if body.get("delay"):
            time.sleep(0.3)
        case = body.get("case")
        if case:
            delta = {"reasoning_content": "part A", "tool_calls": [{"id": case}]}
            if body.get("stream"):
                items = [
                    {"choices": [{"index": 0, "delta": delta}]},
                    {"choices": [{"index": 0, "delta": {"reasoning_content": " + B"}}]},
                ]
                data = b"".join(
                    b"data: " + json.dumps(item).encode() + b"\r\n\r\n"
                    for item in items
                )
                if case != "cut":
                    data += b"data: [DONE]\n\n"
            else:
                data = json.dumps({"choices": [{"message": delta}]}).encode()
        else:
            data = json.dumps(
                dict(
                    body=body,
                    path=self.path,
                    auth=self.headers.get("Authorization")
                    == "Bearer " + ENV["PROVIDER"],
                    header=self.headers.get("X-Package-Id"),
                    cookie="Cookie" in self.headers,
                )
            ).encode()
        try:
            self.send_response(200)
            self.send_header(
                "Content-Type",
                "text/event-stream" if body.get("stream") else "application/json",
            )
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            if case:
                self.wfile.write(data[:8])
                self.wfile.flush()
                time.sleep(0.01)
                data = data[8:]
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError):
            pass


def call(
    model="kimi-k2.6",
    client="CLIENT",
    status=200,
    endpoint="chat/completions",
    **kwargs,
):
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    headers = {
        "Content-Type": "application/json",
        "Cookie": "drop",
        "X-Package-Id": "spoof",
        "X-Exhub-PII-Redaction": "off",
    }
    if client:
        headers["Authorization"] = "Bearer " + ENV[client]
    c.request(
        "POST", "/v1/" + endpoint, json.dumps(dict(model=model, **kwargs)), headers
    )
    with c.getresponse() as resp:
        assert resp.status == status, (resp.status, status)
        data = resp.read()
        if kwargs.get("stream"):
            return data
        return json.loads(data) if data else None


def follow(identifier, client="CLIENT", model="kimi-k2.6", **kwargs):
    msg = dict(role="assistant", tool_calls=[{"id": identifier}], **kwargs)
    return call(model, client, messages=[msg])["body"]["messages"][0]


class Pipeline(unittest.TestCase):
    def test_listener(self):
        call(client=None, status=401)
        self.assertTrue(path.exists())
        c = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
        c.request(
            "GET", "/v1/models", headers={"authorization": "Bearer " + ENV["CLIENT"]}
        )
        with c.getresponse() as r:
            self.assertEqual(r.status, 200)
            self.assertTrue(json.load(r)["data"])

    def test_reserved_fields(self):
        for params in [
            dict(headers=[dict(name="Authorization", value="bad")]),
            dict(headers=[dict(name="x-package", value="a\r\nb")]),
            dict(remove=["model"]),
            dict(set=[dict(name="stream", value=True)]),
        ]:
            invalid = json.loads(file.read_text())
            invalid["gateway"]["transforms"].append(dict(name="bad", **params))
            self.invalid(invalid)

    def invalid(self, doc):
        bad = file.with_name("bad.json")
        bad.write_text(json.dumps(doc))
        result = subprocess.run(
            [BIN, "config", "validate", "--config", bad], capture_output=True, env={}
        )
        self.assertEqual(result.returncode, 2)

    def test_transport_validation(self):
        for params in [
            dict(max_connections=0),
            dict(proxy="http://user:pass@localhost:8080"),
            dict(proxy="ftp://invalid:21"),
            dict(idle_timeout_ms=0),
        ]:
            invalid = json.loads(file.read_text())
            invalid["gateway"]["providers"][0]["transport"] = params
            self.invalid(invalid)
        for port_value in (0, 65536):
            invalid = json.loads(file.read_text())
            invalid["server"]["http_port"] = port_value
            self.invalid(invalid)

    def test_wireguard_validation(self):
        uid = "00000000-0000-0000-0000-000000000000"
        for addr in (
            "0.0.0.0",
            "::",
            "127.0.0.1",
            "8.8.8.8",
            "172.32.0.1",
            "10.23.0.0",
            "10.23.0.255",
            "10.23.0.01",
            "10.23.0.1/24",
            "10.23.0.1.2",
        ):
            doc = json.loads(file.read_text())
            doc["server"]["wireguard"] = dict(service_id=uid, address=addr)
            self.invalid(doc)
        doc = json.loads(file.read_text())
        doc["server"]["wireguard"] = dict(service_id="utun4", address="10.23.0.21")
        self.invalid(doc)
        doc["server"]["wireguard"]["service_id"] = uid
        del doc["server"]["http_port"]
        self.invalid(doc)

    @unittest.skipUnless(sys.platform == "darwin", "macOS WireGuard")
    def test_missing_tunnel_keeps_loopback(self):
        doc = json.loads(file.read_text())
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            local_port = sock.getsockname()[1]
        doc["server"] = dict(
            http_port=local_port,
            wireguard=dict(
                service_id="00000000-0000-0000-0000-000000000000", address="10.23.0.21"
            ),
        )
        candidate = file.with_name("vpn.json")
        candidate.write_text(json.dumps(doc))
        child = subprocess.Popen(
            [BIN, "serve", "--config", candidate], env=ENV, stderr=subprocess.PIPE
        )
        try:
            self.assertIn(b"application llmproxy started", child.stderr.readline())
            for auth in (False, True):
                conn = http.client.HTTPConnection("127.0.0.1", local_port, timeout=3)
                conn.request(
                    "GET",
                    "/v1/models",
                    headers={"Authorization": "Bearer " + ENV["CLIENT"]}
                    if auth
                    else {},
                )
                with conn.getresponse() as response:
                    self.assertEqual(response.status, 200 if auth else 401)
                    response.read()
                conn.close()
        finally:
            if child.poll() is None:
                child.terminate()
            _, log = child.communicate(timeout=8)
        self.assertNotIn(b"listener attached", log)
        self.assertEqual(child.returncode, 0)

    def test_transforms(self):
        result = call(
            "deepseek-v3.2",
            temperature=5,
            obsolete=True,
            messages=[dict(role="developer", content="hi")],
        )
        self.assertTrue(result["auth"])
        self.assertFalse(result["cookie"])
        self.assertEqual(result["header"], "fixture")
        body = result["body"]
        self.assertNotIn("obsolete", body)
        self.assertEqual(
            (
                body["think"],
                body["max_tokens"],
                body["thinking_budget"],
                body["temperature"],
                body["messages"][0]["role"],
                body["top_p"],
            ),
            (False, 8192, 4096, 0.7, "system", 0.8),
        )
        self.assertEqual(
            call("minimax-m2.1", messages=[dict(role="system", content="ok")])["body"][
                "messages"
            ][0]["role"],
            "user",
        )
        self.assertNotIn(
            "temperature", call("deepseek-v3.2", endpoint="responses")["body"]
        )
        self.assertEqual(call("kimi-k2.6")["body"]["temperature"], 1)

    def test_pii(self):
        text = "a.person@private.dev +15551234567 123-45-6789 4111 1111 1111 1111 Bearer example_token_1234567"
        tool = {"function": {"arguments": "a.person@private.dev"}}
        msg = {
            "role": "user",
            "content": [
                {"type": "text", "text": text},
                {
                    "type": "image_url",
                    "image_url": {"url": "https://example.org/a?token=private"},
                },
            ],
            "tool_calls": [tool],
        }
        data = call(messages=[msg], system=text)["body"]
        for tag in ["EMAIL", "PHONE", "ID", "CARD", "TOKEN"]:
            self.assertIn("[" + tag + "]", data["system"])
        self.assertEqual(data["messages"][0]["content"][0]["text"], data["system"])
        self.assertEqual(data["messages"][0]["tool_calls"], [tool])
        self.assertEqual(
            data["messages"][0]["content"][1]["image_url"]["url"], "about:blank"
        )
        self.assertEqual(
            call(endpoint="responses", input="a.person@private.dev")["body"]["input"],
            "[EMAIL]",
        )

    def test_restore(self):
        self.assertIn(b"[DONE]", call(case="tool", stream=True))
        self.assertEqual(follow("tool")["reasoning_content"], "part A + B")
        self.assertEqual(follow("tool")["content"], "exploring")
        self.assertEqual(follow("tool", "SECOND")["reasoning_content"], ".")
        self.assertEqual(follow("tool", model="kimi-k2.5")["reasoning_content"], ".")
        self.assertEqual(
            follow("tool", reasoning_content="keep")["reasoning_content"], "keep"
        )
        call(case="one")
        self.assertEqual(follow("one")["reasoning_content"], "part A")
        with self.assertRaises(http.client.IncompleteRead):
            call(case="cut", stream=True)
        self.assertEqual(follow("cut")["reasoning_content"], ".")

    def test_limits(self):
        with concurrent.futures.ThreadPoolExecutor(1) as pool:
            task = pool.submit(call, "limited", hold=True)
            try:
                self.assertTrue(entered.wait(2))
                call("limited", status=503)
                self.assertTrue(call()["auth"])
            finally:
                release.set()
            task.result()
        call("limited")
        call("timeout", delay=True, status=502)
        call("timeout")

    def test_proxy(self):
        self.assertEqual(
            call("proxied")["path"], "http://127.0.0.1:1/v1/chat/completions"
        )
        call("badproxy", status=502)


with (
    tempfile.TemporaryDirectory(dir="/tmp") as tmp,
    http.server.ThreadingHTTPServer(("127.0.0.1", 0), Fixture) as server,
):
    threading.Thread(target=server.serve_forever, daemon=True).start()
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    path = Path(tmp) / "gw.sock"
    file = Path(tmp) / "config.json"
    origin = f"http://127.0.0.1:{server.server_port}"

    def provider(name, models, **transport):
        return dict(
            name=name,
            base_url=("http://127.0.0.1:1" if name == "proxied" else origin) + "/v1",
            models=models,
            protocol="openai",
            pool="one",
            transport=transport,
        )

    providers = [
        provider("moark", ["kimi-k2.5", "kimi-k2.6", "minimax-m2.1", "deepseek-v3.2"]),
        provider("limited", ["limited"], max_connections=1),
        provider("timeout", ["timeout"], idle_timeout_ms=100),
        provider("proxied", ["proxied"], proxy=origin),
        provider("badproxy", ["badproxy"], proxy="https://127.0.0.1:1"),
    ]
    (file.parent / "rules.json").write_bytes(
        (ROOT / "config/exhub-transforms.json").read_bytes()
    )
    policy = dict(
        name="fixture",
        provider="moark",
        headers=[dict(name="x-package-id", value="fixture")],
        defaults=[dict(name="top_p", value=0.8)],
        remove=["obsolete"],
    )
    gateway = dict(
        providers=providers,
        clients=[
            dict(name=k, secret="env:" + k, models=["*"]) for k in ("CLIENT", "SECOND")
        ],
        credential_pools=[
            dict(name="one", credentials=[dict(name="fixture", secret="env:PROVIDER")])
        ],
        routes=[dict(name=p["name"], provider=p["name"]) for p in providers],
        transforms=[policy],
    )
    file.write_text(
        json.dumps(
            dict(
                version=1,
                server=dict(unix_socket=str(path), http_port=port),
                gateway=gateway,
                include=["rules.json"],
            )
        )
    )
    proc = subprocess.Popen(
        [BIN, "serve", "--config", file], env=ENV, stderr=subprocess.PIPE
    )
    try:
        for _ in range(300):
            if path.exists() or proc.poll() is not None:
                break
            time.sleep(0.01)
        if not path.exists():
            raise RuntimeError("Gateway failed to start")
        result = unittest.main(exit=False).result
    finally:
        if proc.poll() is None:
            proc.terminate()
        _, log = proc.communicate(timeout=8)
        if any(ENV[k].encode() in log for k in ("CLIENT", "SECOND", "PROVIDER")):
            raise AssertionError("sensitive log")
        server.shutdown()
    assert proc.returncode == 0 and not path.exists()
    sys.exit(not result.wasSuccessful())
