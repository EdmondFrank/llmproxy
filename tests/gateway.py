"""Isolated CLI and Unix gateway tests. No inherited credentials or external traffic."""

import http.client
import http.server
import json
import os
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
ENV = {key: secrets.token_urlsafe(32) for key in ("CLIENT", "FIRST", "SECOND")}


class Mock(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        auth = self.headers.get("Authorization", "")
        api = self.headers.get("x-api-key", "")
        name = "unknown"
        for key in ("FIRST", "SECOND"):
            if auth == "Bearer " + ENV[key] and not api:
                name = key
            if (
                api == ENV[key]
                and not auth
                and self.headers.get("anthropic-version") == "2023-06-01"
            ):
                name = "anthropic-" + key
        if self.headers.get("Cookie") or self.headers.get("x-exhub-origin"):
            name = "leak"
        data = json.dumps([self.path, name, body]).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


class Client(http.client.HTTPConnection):
    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX)
        self.sock.settimeout(4)
        self.sock.connect(str(path))


def invoke(*args, config=None, env=None, valid=True):
    result = subprocess.run(
        [BIN, *args, "--config", config or file],
        capture_output=True,
        env=env or {},
        timeout=6,
    )
    if any(token.encode() in result.stdout + result.stderr for token in ENV.values()):
        raise AssertionError("secret in CLI output")
    if (result.returncode == 0) != valid:
        raise AssertionError(f"Unexpected CLI status {result.returncode}")
    return result.stdout


def call(body=None, endpoint="/v1/chat/completions", auth=True, status=200, extra=None):
    c = Client("local")
    headers = {
        "Cookie": "drop",
        "x-exhub-origin": "drop",
        "Content-Type": "application/json",
    }
    if auth:
        headers["Authorization"] = "Bearer " + ENV["CLIENT"]
    headers.update(extra or {})
    c.request(
        "GET" if body is None else "POST",
        endpoint,
        body
        if isinstance(body, bytes)
        else json.dumps(body)
        if body is not None
        else None,
        headers,
    )
    with c.getresponse() as r:
        if r.status != status:
            raise AssertionError(f"expected {status}, received {r.status}")
        data = r.read()
        if any(token.encode() in data for token in ENV.values()):
            raise AssertionError("secret in response")
        return json.loads(data) if data else None


def expect_call(expect, version=b"HTTP/1.1"):
    body = json.dumps({"model": "fast"}).encode()
    s = socket.socket(socket.AF_UNIX)
    s.settimeout(4)
    s.connect(str(path))
    head = (
        b"POST /v1/chat/completions " + version + b"\r\n"
        b"Host: local\r\n"
        b"Content-Type: application/json\r\n"
        b"Authorization: Bearer " + ENV["CLIENT"].encode() + b"\r\n"
    )
    if expect is not None:
        head += b"Expect: " + expect + b"\r\n"
    head += b"Content-Length: " + str(len(body)).encode() + b"\r\n\r\n"
    if version == b"HTTP/1.1":
        s.sendall(head)
        data = s.recv(1024)
        if data.startswith(b"HTTP/1.1 100 Continue"):
            s.sendall(body)
    else:
        s.sendall(head + body)
        data = b""
    while True:
        chunk = s.recv(65536)
        if not chunk:
            break
        data += chunk
    s.close()
    return data


class Gateway(unittest.TestCase):
    def test_configuration(self):
        invoke("config", "validate", config=ROOT / "config/example.json")
        invoke("config", "check", valid=False)
        invoke("config", "check", env=ENV)
        self.assertNotIn(b"env:", invoke("config", "show", env=ENV))
        invoke("providers", "list")
        invoke("models", "list")
        invoke("config", "check", env={**ENV, "CLIENT": ENV["FIRST"]}, valid=False)

    def test_allow_insecure_http(self):
        doc = json.loads(file.read_text())
        bad = file.with_name("insecure.json")
        for url, allow, pool, valid in [
            ("http://192.0.2.10:8317/v1", None, True, False),
            ("http://192.0.2.10:8317/v1", False, True, False),
            ("http://192.0.2.10:8317/v1", True, True, True),
            ("http://[2001:db8::10]:8317/v1", True, True, False),
            ("http://192.0.2.10:8317/v1", True, False, False),
            ("http://127.0.0.1:8317/v1", None, False, True),
            ("http://127.0.0.1:8317/v1", True, False, True),
            ("http://192.0.2.10:8317/", True, True, False),
            ("http://user:pass@192.0.2.10:8317/v1", True, True, False),
            ("ftp://192.0.2.10:8317/v1", True, True, False),
        ]:
            doc2 = json.loads(json.dumps(doc))
            p = doc2["gateway"]["providers"][0]
            p["base_url"] = url
            if allow is None:
                p.get("transport", {}).pop("allow_insecure_http", None)
            else:
                p.setdefault("transport", {})["allow_insecure_http"] = allow
            if pool:
                p["pool"] = "cost"
            else:
                p.pop("pool", None)
            bad.write_text(json.dumps(doc2))
            invoke("config", "validate", config=bad, valid=valid)
            invoke("config", "check", config=bad, env=ENV, valid=valid)

    def test_reject_invalid(self):
        bad = file.with_name("bad.json")
        for before, after in [
            ('"version": 1', '"version": 2'),
            ('"version": 1', '"version": "1"'),
            ('"priority": 10', '"priority": "10"'),
            ('"protocol": "openai"', '"protocol": 0'),
            ('"version": 1', '"version": 1, "version": 1'),
            ('"version": 1', '"bad": 1'),
            ("env:FIRST", "plaintext"),
            ('"priority": 10', '"priority": 10, "bad": 1'),
            ('"pool": "cost"', '"pool": "absent"'),
            ('"provider": "one"', '"provider": "absent"'),
            ("http://127.0.0.1:", "http://remote.invalid:"),
            ('"name": "two"', '"name": "one"'),
            ('"version": 1', '"version": 1,"include":["../bad.json"]'),
        ]:
            text = file.read_text()
            self.assertIn(before, text)
            bad.write_text(text.replace(before, after))
            invoke("config", "validate", config=bad, valid=False)

    def test_cost(self):
        for n, expected in ((99, "a"), (100, "b"), (101, "b")):
            d = json.loads(
                invoke(
                    "routes",
                    "explain",
                    "--client",
                    "editor",
                    "--model",
                    "fast",
                    "--tokens",
                    str(n),
                )
            )
            self.assertEqual(d["credential"], expected)
        self.assertEqual(call({"model": "fast"})[1], "FIRST")
        self.assertEqual(call({"model": "fast", "content": "a" * 500})[1], "SECOND")

    def test_expect_continue(self):
        data = expect_call(b"100-continue")
        self.assertTrue(data.startswith(b"HTTP/1.1 100 Continue\r\n\r\n"), data[:80])
        self.assertIn(b"HTTP/1.1 200 Upstream", data)
        self.assertIn(b'"qwen3"', data)
        data = expect_call(b"100-continue", b"HTTP/1.0")
        self.assertTrue(data.startswith(b"HTTP/1.1 200 Upstream"), data[:80])
        data = expect_call(b"other")
        self.assertTrue(data.startswith(b"HTTP/1.1 417 Expectation Failed"), data[:80])

    def test_identity(self):
        call({"model": "fast"}, auth=False, status=401)
        call({"model": "fast"}, extra={"Authorization": "Bearer invalid"}, status=401)
        call({"model": "fast"}, extra={"x-api-key": "ambiguous"}, status=401)
        call({"model": "denied"}, status=403)
        call({"model": "fast"}, endpoint="/v1/messages", status=404)
        call({"model": "fast"}, endpoint="/v1/responses?q=1", status=404)
        call(b'{"model":"fast","model":"other"}', status=400)
        call(b"[" * 66 + b"]" * 66, status=413)

    def test_alias_and_variant(self):
        self.assertEqual(call({"model": "fast"})[2]["model"], "qwen3")
        data = call(
            {
                "model": "qwen3--no-think+keep-think+effort-medium+kv-test=true",
                "precise": 123456789012345678901,
            }
        )[2]
        self.assertEqual(
            data,
            {
                "model": "qwen3",
                "reasoning_effort": "medium",
                "precise": 123456789012345678901,
                "chat_template_kwargs": {
                    "enable_thinking": False,
                    "preserve_thinking": True,
                    "test": True,
                },
            },
        )
        model = "qwen3--unknown"
        self.assertEqual(json.loads(invoke("models", "resolve", model))["base"], model)

    def test_case_alias_with_modifiers(self):
        body = call({"model": "Qwen3--no-think+effort-medium"})[2]
        self.assertEqual(body["model"], "qwen3")
        self.assertEqual(body["reasoning_effort"], "medium")
        self.assertFalse(body["chat_template_kwargs"]["enable_thinking"])
        call({"model": "Qwen3--unknown"}, status=403)

    def test_models(self):
        models = call(endpoint="/v1/models")["data"]
        self.assertEqual(
            {m["id"] for m in models}, {"fast", "Qwen3", "qwen3", "claude"}
        )

    def test_priority_and_protocol(self):
        self.assertEqual(
            call({"model": "fast"}, endpoint="/v1/responses")[0], "/other/v1/responses"
        )
        for name in ("FIRST", "SECOND", "FIRST"):
            self.assertEqual(
                call(
                    {"model": "claude"},
                    endpoint="/v1/messages",
                    auth=False,
                    extra={"x-api-key": ENV["CLIENT"]},
                )[:2],
                ["/ant/v1/messages", "anthropic-" + name],
            )


with (
    tempfile.TemporaryDirectory(dir="/tmp") as tmp,
    http.server.ThreadingHTTPServer(("127.0.0.1", 0), Mock) as server,
):
    threading.Thread(target=server.serve_forever, daemon=True).start()
    path = Path(tmp) / "gateway.sock"
    file = Path(tmp) / "config.json"
    db = Path(tmp) / "usage.sqlite"
    origin = "http://127.0.0.1:" + str(server.server_port)
    credentials = [
        dict(name="a", secret="env:FIRST"),
        dict(name="b", secret="env:SECOND", billing="request", weight=100),
    ]
    file.write_text(
        json.dumps(
            dict(
                version=1,
                usage_db=str(db),
                access_log=True,
                server=dict(unix_socket=str(path)),
                gateway=dict(
                    providers=[
                        dict(
                            name="one",
                            protocol="openai",
                            base_url=origin + "/v1",
                            models=["qwen3", "other"],
                            pool="cost",
                        ),
                        dict(
                            name="two",
                            protocol="openai",
                            base_url=origin + "/other/v1",
                            models=["qwen3"],
                            pool="cost",
                        ),
                        dict(
                            name="anthropic",
                            protocol="anthropic",
                            base_url=origin + "/ant/v1",
                            models=["claude"],
                            pool="rotate",
                        ),
                    ],
                    credential_pools=[
                        dict(
                            name="cost",
                            strategy="minimum_cost",
                            credentials=credentials,
                        ),
                        dict(
                            name="rotate",
                            strategy="round_robin",
                            credentials=credentials,
                        ),
                    ],
                    clients=[
                        dict(
                            name="editor",
                            secret="env:CLIENT",
                            models=["qwen3", "claude"],
                        )
                    ],
                    aliases=[
                        dict(name="fast", model="qwen3"),
                        dict(name="Qwen3", model="qwen3"),
                    ],
                    routes=[
                        dict(name="default", provider="one"),
                        dict(
                            name="priority",
                            priority=10,
                            endpoint="responses",
                            provider="two",
                        ),
                        dict(name="messages", provider="anthropic"),
                    ],
                ),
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
        assert path.exists() and os.stat(path).st_mode & 0o077 == 0
        result = unittest.main(exit=False).result
    finally:
        if proc.poll() is None:
            proc.terminate()
        _, log = proc.communicate(timeout=8)
        if any(token.encode() in log for token in ENV.values()):
            raise AssertionError("secret in logs")
        server.shutdown()
    assert proc.returncode == 0 and not path.exists()
    logs = [
        json.loads(line)
        for line in Path(str(db) + ".access.jsonl").read_text().splitlines()
    ]
    rejected = {(r["status"], r["reason"]) for r in logs if r["outcome"] == "rejected"}
    assert (401, "unauthorized") in rejected
    assert (403, "forbidden") in rejected
    assert (404, "no_route") in rejected
    assert (413, "payload_too_large") in rejected
    assert (417, "unsupported_expectation") in rejected
    assert all(r["reason"] is None for r in logs if r["outcome"] == "completed")
    sys.exit(not result.wasSuccessful())
