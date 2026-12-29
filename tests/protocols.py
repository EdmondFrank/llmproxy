"""Protocol and accounting fixtures. No real providers, no credentials logged."""

import http.client
import http.server
import json
import secrets
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

BIN = Path(sys.argv.pop(1)).resolve()
ENV = {k: secrets.token_urlsafe(32) for k in ("CLIENT", "UPSTREAM")}
formats = ["chat", "messages", "responses", "gemini"]
usage = {"input_tokens": 11, "output_tokens": 7}
chat_usage = {"prompt_tokens": 11, "completion_tokens": 7}
gem_usage = {"promptTokenCount": 11, "candidatesTokenCount": 7}


def route(ep, model, stream):
    return {
        "chat": "/v1/chat/completions",
        "messages": "/v1/messages",
        "responses": "/v1/responses",
        "gemini": "/v1beta/models/"
        + model
        + (":streamGenerateContent?alt=sse" if stream else ":generateContent"),
    }[ep]


def payload(ep, model, stream, prompt):
    body = {"model": model, "stream": stream}
    if ep == "gemini":
        return {"contents": [{"role": "user", "parts": [{"text": prompt}]}]}
    if ep == "responses":
        body["input"] = prompt
    else:
        body["messages"] = [{"role": "user", "content": prompt}]
    if ep == "messages":
        body["max_tokens"] = 100
    return body


def frames(ep, stream):
    if ep == "chat":
        msg = {"role": "assistant", "content": "hello"}
        if stream:
            return [
                {"choices": [{"delta": msg}]},
                {"choices": [], "usage": chat_usage},
                "[DONE]",
            ]
        return dict(choices=[dict(message=msg)], usage=chat_usage)
    if ep == "messages":
        if stream:
            return [
                dict(
                    type="message_start",
                    message=dict(usage={"input_tokens": 11, "output_tokens": 1}),
                ),
                dict(
                    type="content_block_delta",
                    delta=dict(type="text_delta", text="hello"),
                ),
                dict(type="message_delta", usage=dict(output_tokens=7)),
                dict(type="message_stop"),
            ]
        return dict(content=[dict(type="text", text="hello")], usage=usage)
    if ep == "responses":
        if stream:
            return [
                dict(type="response.output_text.delta", delta="hello"),
                dict(type="response.completed", response=dict(usage=usage)),
            ]
        return dict(
            output=[
                dict(type="message", content=[dict(type="output_text", text="hello")])
            ],
            usage=usage,
        )
    body = dict(
        candidates=[
            dict(content=dict(parts=[dict(text="hello")]), finishReason="STOP")
        ],
        usageMetadata=gem_usage,
    )
    return [body] if stream else body


class Fixture(http.server.BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        raw = self.rfile.read(int(self.headers["Content-Length"]))
        body = json.loads(raw)
        model = body.get("model") or self.path.split("/")[-1].split(":")[0]
        ep = model.split("-")[0]
        stream = body.get("stream") or "streamGenerateContent" in self.path
        auth = {"gemini": "x-goog-api-key", "messages": "x-api-key"}.get(
            ep, "authorization"
        )
        if self.headers.get(auth, "").removeprefix("Bearer ") != ENV[
            "UPSTREAM"
        ] or self.path != route(ep, model, stream):
            self.send_error(400)
            return
        if b"fixture-only" not in raw:
            self.send_error(400)
            return
        if model == "chat-busy":
            self.send_error(503, "fixture-private-error")
            return
        result = frames(ep, stream)
        if model == "chat-reason":
            result.insert(
                0, dict(choices=[dict(delta=dict(reasoning_content="fixture summary"))])
            )
        if model == "chat-tool":
            result = [
                dict(
                    choices=[
                        dict(
                            delta=dict(
                                tool_calls=[
                                    dict(
                                        index=0,
                                        id="call1",
                                        function=dict(name="ping", arguments='{"v":'),
                                    )
                                ]
                            )
                        )
                    ]
                ),
                dict(
                    choices=[
                        dict(
                            delta=dict(
                                tool_calls=[
                                    dict(index=0, function=dict(arguments="1}"))
                                ]
                            )
                        )
                    ]
                ),
                dict(choices=[], usage=chat_usage),
                "[DONE]",
            ]
        if model.endswith("-cut"):
            if ep == "gemini":
                del result[-1]["candidates"][0]["finishReason"]
            else:
                result.pop()
        if model == "messages-wrong":
            result[-1] = "[DONE]"
        if model == "chat-est":
            result.pop("usage")
        if stream:
            encoded = b"".join(
                b"data: "
                + (json.dumps(v).encode() if isinstance(v, dict) else v.encode())
                + b"\r\n\r\n"
                for v in result
            )
        else:
            encoded = json.dumps(result).encode()
        self.send_response(200)
        self.send_header(
            "Content-Type", "text/event-stream" if stream else "application/json"
        )
        self.send_header("Content-Length", str(len(encoded)))
        self.end_headers()
        self.wfile.write(encoded[:9])
        self.wfile.flush()
        time.sleep(0.003)
        self.wfile.write(encoded[9:])


observed_ids = set()


def call(ep, model, stream=False, override=None, status=200):
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=4)
    body = payload(ep, model, stream, "fixture-only")
    body.update(override or {})
    c.request(
        "POST",
        route(ep, model, stream),
        json.dumps(body),
        {
            "Authorization": "Bearer " + ENV["CLIENT"],
            "Content-Type": "application/json",
        },
    )
    with c.getresponse() as r:
        request_id = r.getheader("X-LLMProxy-Request-ID")
        if request_id:
            assert len(request_id) == 32 and request_id not in observed_ids
            observed_ids.add(request_id)
        assert r.status == status, (r.status, status)
        return r.read()


class Protocols(unittest.TestCase):
    def test_matrix(self):
        for upstream in formats:
            for downstream in formats:
                for stream in (False, True):
                    with self.subTest(up=upstream, down=downstream, stream=stream):
                        raw = call(downstream, upstream + "-test", stream)
                        self.assertIn(b"hello", raw)
                        if stream:
                            self.assertIn(
                                {
                                    "chat": b"[DONE]",
                                    "messages": b"message_stop",
                                    "responses": b"response.completed",
                                    "gemini": b"finishReason",
                                }[downstream],
                                raw,
                            )
                            for line in raw.splitlines():
                                if line.startswith(b"data:") and b"[DONE]" not in line:
                                    json.loads(line[5:])
                        else:
                            self.assertIn(
                                {
                                    "chat": "choices",
                                    "messages": "content",
                                    "responses": "output",
                                    "gemini": "candidates",
                                }[downstream],
                                json.loads(raw),
                            )

    def test_reasoning(self):
        raw = call("responses", "chat-reason", True)
        events = [
            json.loads(line[5:])
            for line in raw.splitlines()
            if line.startswith(b"data:")
        ]
        self.assertEqual(
            [item["type"] for item in events[-1]["response"]["output"]],
            ["reasoning", "message"],
        )
        self.assertEqual(
            [
                e["output_index"]
                for e in events
                if e["type"] == "response.output_text.delta"
            ],
            [1],
        )

    def test_split_tool(self):
        raw = call(
            "messages",
            "chat-tool",
            True,
            {"tools": [{"name": "ping", "input_schema": {"type": "object"}}]},
        )
        events = [
            json.loads(line[5:])
            for line in raw.splitlines()
            if line.startswith(b"data:")
        ]
        args = [
            event["delta"]["partial_json"]
            for event in events
            if event.get("delta", {}).get("type") == "input_json_delta"
        ]
        self.assertEqual(json.loads("".join(args)), {"v": 1})
        self.assertIn(b"tool_use", raw)

    def test_reject_loss(self):
        call(
            "chat",
            "messages-test",
            override={"response_format": {"type": "json_object"}},
            status=400,
        )
        call(
            "messages",
            "chat-test",
            override={"messages": [{"role": "user", "content": [{"type": "image"}]}]},
            status=400,
        )

    def test_incomplete(self):
        with self.assertRaises(http.client.IncompleteRead):
            call("messages", "chat-cut", True)

    def test_native_missing_terminal(self):
        for ep in formats:
            with (
                self.subTest(ep=ep),
                self.assertRaises(http.client.IncompleteRead) as exc,
            ):
                call(ep, ep + "-cut", True)
            self.assertIn(b"data:", exc.exception.partial)
        with self.assertRaises(http.client.IncompleteRead):
            call("messages", "messages-wrong", True)

    def test_access_errors(self):
        call("chat", "chat-busy", status=503)
        c = http.client.HTTPConnection("127.0.0.1", port, timeout=4)
        c.request("GET", "/v1/models", headers={"X-Request-ID": "fixture-private-id"})
        self.assertEqual(c.getresponse().status, 401)
        c.close()

    def test_estimate(self):
        self.assertIn("choices", json.loads(call("chat", "chat-est")))


with (
    tempfile.TemporaryDirectory(dir="/tmp") as tmp,
    http.server.ThreadingHTTPServer(("127.0.0.1", 0), Fixture) as server,
):
    import socket

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    threading.Thread(target=server.serve_forever, daemon=True).start()
    root = Path(tmp)
    file = root / "gateway.json"
    db = root / "usage.sqlite"
    providers = [
        dict(
            name=ep,
            protocol={"chat": "openai", "messages": "anthropic"}.get(ep, ep),
            convert=True,
            models=[ep + "-test", ep + "-*"],
            pool="test",
            base_url=f"http://127.0.0.1:{server.server_port}/"
            + ("v1beta" if ep == "gemini" else "v1"),
            pricing=dict(input_per_million=2, output_per_million=5),
        )
        for ep in formats
    ]
    gateway = dict(
        providers=providers,
        clients=[dict(name="editor", secret="env:CLIENT", models=["*"])],
        credential_pools=[
            dict(name="test", credentials=[dict(name="key", secret="env:UPSTREAM")])
        ],
        routes=[dict(name=ep, provider=ep) for ep in formats],
    )
    file.write_text(
        json.dumps(
            dict(
                version=1,
                usage_db=str(db),
                access_log=True,
                server=dict(http_port=port),
                gateway=gateway,
            )
        )
    )
    access = Path(str(db) + ".access.jsonl")
    access.symlink_to(root / "must-not-create")
    assert (
        subprocess.run(
            [BIN, "serve", "--config", file], env=ENV, capture_output=True, timeout=4
        ).returncode
        != 0
    )
    assert not (root / "must-not-create").exists()
    access.unlink()
    access.write_bytes(b"x" * ((4 << 20) - 1) + b"\n")
    access.chmod(0o600)
    proc = subprocess.Popen(
        [BIN, "serve", "--config", file], env=ENV, stderr=subprocess.PIPE
    )
    try:
        startup = proc.stderr.readline()
        assert b"application llmproxy started" in startup, startup[:120]
        result = unittest.main(exit=False).result
    finally:
        if proc.poll() is None:
            proc.terminate()
        proc.wait(10)
    if not result.wasSuccessful():
        sys.exit(1)
    assert proc.returncode == 0
    assert access.stat().st_mode & 0o777 == 0o600
    assert Path(str(access) + ".1").stat().st_size == (4 << 20)
    raw = access.read_bytes()
    for forbidden in [
        *ENV.values(),
        "fixture-only",
        "fixture summary",
        "hello",
        "fixture-private",
        "chat-busy",
    ]:
        assert forbidden.encode() not in raw
    logs = [json.loads(line) for line in raw.splitlines()]
    assert len({r["request_id"] for r in logs}) == len(logs)
    assert len(observed_ids) == len(logs) - 1 and observed_ids <= {
        r["request_id"] for r in logs
    }
    observed_ids.clear()
    assert any(
        r["status"] == 401 and r["client"] == "" and r["outcome"] == "rejected"
        for r in logs
    )
    assert any(
        r["upstream_status"] == 503 and r["outcome"] == "upstream_error" for r in logs
    )
    assert sum(r["outcome"] == "interrupted" for r in logs) == 6
    successes = [r for r in logs if r["outcome"] == "completed"]
    assert len(successes) == 35
    assert sum(r["estimated"] for r in successes) == 1
    assert all(r["client"] == "editor" for r in successes)
    assert all(r["ttft_ms"] is None for r in successes if not r["stream"])
    streamed = [r for r in successes if r["stream"] and r["model"].endswith("-test")]
    assert all(r["terminal_event_seen"] is None for r in logs if not r["stream"])
    assert all(
        r["terminal_event_seen"] is True
        and r["timeout_reason"] is None
        and r["upstream_bytes_received"] > 0
        and r["downstream_bytes_sent"] > 0
        and 0 <= r["last_upstream_activity_ms"] <= r["duration_ms"]
        for r in streamed
    )
    assert len(streamed) == 16 and all(
        0 <= r["ttft_ms"] <= r["duration_ms"] for r in streamed
    )
    assert all(
        r["input"] == 11 and r["output"] == 7 and abs(r["cost_usd"] - 57e-6) < 1e-10
        for r in streamed
    )
    # No ledger, admin socket or quotas: native terminal checks must still run.
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    bare = root / "bare.json"
    bare.write_text(
        json.dumps(dict(version=1, server=dict(http_port=port), gateway=gateway))
    )
    proc = subprocess.Popen(
        [BIN, "serve", "--config", bare], env=ENV, stderr=subprocess.PIPE
    )
    try:
        assert b"application llmproxy started" in proc.stderr.readline()
        Protocols("test_native_missing_terminal").test_native_missing_terminal()
        assert b"[DONE]" in call("chat", "chat-ok", True)
    finally:
        if proc.poll() is None:
            proc.terminate()
        proc.wait(10)
        server.shutdown()
    assert not observed_ids
    assert db.stat().st_mode & 0o077 == 0
    with sqlite3.connect(db) as con:
        assert con.execute("select count(*) from usage").fetchone() == (35,)
        assert con.execute(
            "select count(*) from usage where input=11 and output=7 and estimated=0"
        ).fetchone() == (34,)
        assert b"fixture-only" not in db.read_bytes()
    report = subprocess.check_output([BIN, "usage", "stats", "--config", file], env={})
    rows = [json.loads(line) for line in report.splitlines()]
    assert len(rows) == 7 and sum(r["requests"] for r in rows) == 35
    assert sum(r["estimated"] for r in rows) == 1
    assert all(
        abs(r["cost_usd"] - r["requests"] * 57e-6) < 1e-10
        for r in rows
        if r["estimated"] == 0
    )
