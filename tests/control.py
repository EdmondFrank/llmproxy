"""Local multi-worker fault injection. No provider access."""

import concurrent.futures
import http.client
import http.server
import json
import os
import resource
from pathlib import Path
import secrets
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest

BIN = Path(sys.argv.pop(1)).resolve()
ENV = {k: secrets.token_urlsafe(32) for k in ("CLIENT", "ROTATED", "KEY_A", "KEY_B")}


class Mock(http.server.BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["content-length"])))
        label = (
            "A"
            if self.headers.get("authorization") == "Bearer " + ENV["KEY_A"]
            else "B"
            if self.headers.get("authorization") == "Bearer " + ENV["KEY_B"]
            else "wrong"
        )
        upstream = self.path.split("/")[1]
        self.server.hits.append((upstream, label))
        if upstream == "slow":
            time.sleep(0.08)
        status = body.get("status", 200)
        data = json.dumps(
            dict(
                upstream=upstream,
                key=label,
                usage=dict(prompt_tokens=4, completion_tokens=2),
            )
        ).encode()
        if body.get("stream"):
            data = b"data: " + data + b"\n\ndata: [DONE]\n\n"
        self.send_response(status)
        self.send_header("Content-Length", str(len(data)))
        self.send_header(
            "Content-Type",
            "text/event-stream" if body.get("stream") else "application/json",
        )
        self.end_headers()
        if body.get("stream"):
            self.wfile.write(data[:7])
            self.wfile.flush()
            self.server.started.set()
            self.server.resume.wait(4)
            data = data[7:]
        self.wfile.write(data)


class Local(http.client.HTTPConnection):
    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX)
        self.sock.settimeout(6)
        self.sock.connect(self.host)


class ControlFixture(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(dir="/tmp")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.admin = str(self.root / "admin.sock")
        self.sock = str(self.root / "gateway.sock")
        self.file = self.root / "cfg.json"
        server = self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Mock)
        server.hits = []
        server.started = threading.Event()
        server.resume = threading.Event()
        threading.Thread(target=lambda: server.serve_forever(0.02), daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.providers = [
            dict(
                name=name,
                models=["*"],
                base_url=f"http://127.0.0.1:{server.server_port}/{name}",
                protocol="openai",
                pool="keys",
                pricing={"input_per_million": 1, "output_per_million": 1},
                breaker={"failures": 2, "cooldown_ms": 300},
            )
            for name in ("slow", "fast")
        ]
        self.client = dict(name="pi", secret="env:CLIENT", models=["*"])
        self.routes = [dict(name="first", provider="fast")]
        self.pool = dict(
            name="keys",
            cooldown_ms=600,
            credentials=[
                dict(name="first", secret="env:KEY_A"),
                dict(name="second", secret="env:KEY_B"),
            ],
        )
        self.doc = dict(
            version=1,
            admin_socket=self.admin,
            drain_timeout_ms=2500,
            server=dict(unix_socket=self.sock),
            gateway=dict(
                clients=[self.client],
                providers=self.providers,
                credential_pools=[self.pool],
                routes=self.routes,
            ),
        )
        self.save()
        reserved = []
        try:
            if getattr(self, "high_descriptors", False):
                soft, _ = resource.getrlimit(resource.RLIMIT_NOFILE)
                if soft != resource.RLIM_INFINITY and soft < 1280:
                    self.skipTest("needs at least 1280 file descriptors")
                while not reserved or reserved[-1] < 960:
                    reserved.append(os.open(os.devnull, os.O_RDONLY))
            self.start_proxy(reserved)
        finally:
            for fd in reserved:
                os.close(fd)

    def start_proxy(self, pass_fds):
        self.proc = subprocess.Popen(
            [BIN, "serve", "--config", self.file],
            env=ENV,
            pass_fds=pass_fds,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
        )
        self.addCleanup(self.stop)
        for _ in range(300):
            if Path(self.admin).exists() or self.proc.poll() is not None:
                break
            time.sleep(0.01)
        self.assertTrue(Path(self.admin).exists())

    def stop(self):
        self.server.resume.set()
        if self.proc.poll() is None:
            self.proc.terminate()
        try:
            _, log = self.proc.communicate(timeout=6)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait()
            raise
        self.assertEqual(self.proc.returncode, 0)
        self.assertFalse(any(v.encode() in log for v in ENV.values()))
        self.assertFalse(Path(self.admin).exists())

    def save(self):
        tmp = self.file.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.doc))
        tmp.replace(self.file)

    def manage(self, path="/admin/status", status=200, method="GET"):
        c = Local(self.admin)
        c.request(method, path)
        with c.getresponse() as r:
            self.assertEqual(r.status, status)
            raw = r.read()
            self.assertFalse(any(v.encode() in raw for v in ENV.values()))
            return raw.decode() if path == "/metrics" else json.loads(raw)

    def reload(self, status=200):
        self.save()
        return self.manage("/admin/config/reload", status, "POST")

    def call(self, expect=200, token="CLIENT", **kwargs):
        c = Local(self.sock)
        c.request(
            "POST",
            "/v1/chat/completions",
            json.dumps(dict(model="test", messages=[], **kwargs)),
            {"Authorization": "Bearer " + ENV[token]},
        )
        with c.getresponse() as r:
            self.assertEqual(r.status, expect)
            raw = r.read()
            return raw if kwargs.get("stream") else json.loads(raw) if raw else None


class StreamTimeouts(ControlFixture):
    def start_proxy(self, pass_fds):
        self.doc.update(usage_db=str(self.root / "usage.sqlite"), access_log=True)
        self.save()
        super().start_proxy(pass_fds)

    def check_timeout(self, reason, **transport):
        # Hold the HTTP 200 stream open after seven bytes. Only one timer can win.
        self.providers[1]["transport"] = transport
        self.reload()
        with self.assertRaises(http.client.IncompleteRead):
            self.call(stream=True)
        self.server.resume.set()
        log = self.root / "usage.sqlite.access.jsonl"
        for _ in range(200):
            if log.exists() and log.stat().st_size:
                break
            time.sleep(0.01)
        row = json.loads(log.read_text())
        self.assertEqual(row["status"], 200)
        self.assertEqual(row["outcome"], "timeout")
        self.assertEqual(row["timeout_reason"], reason)
        self.assertEqual(row["reason"], reason)
        self.assertIs(row["terminal_event_seen"], False)
        self.assertEqual(row["upstream_bytes_received"], 7)
        self.assertLess(row["last_upstream_activity_ms"], row["duration_ms"])
        self.assertGreater(row["downstream_bytes_sent"], 7)
        self.assertIsNone(row["output"])
        self.assertEqual(len(self.server.hits), 1)

    def test_idle(self):
        self.check_timeout("upstream_idle", idle_timeout_ms=300, request_timeout_ms=5000)

    def test_total(self):
        self.check_timeout("request_deadline", idle_timeout_ms=5000, request_timeout_ms=300)


class HighDescriptors(ControlFixture):
    high_descriptors = True

    def test_high_descriptors(self):
        # Leave the listeners below FD_SETSIZE, but force some accepted and
        # upstream sockets above it. Keep a live stream across the burst.
        clients = []
        with concurrent.futures.ThreadPoolExecutor(1) as ex:
            pending = ex.submit(self.call, stream=True)
            try:
                self.assertTrue(self.server.started.wait(2))
                for _ in range(96):
                    client = socket.socket(socket.AF_UNIX)
                    clients.append(client)
                    client.settimeout(2)
                    client.connect(self.sock)
                for _ in range(20):
                    metrics = self.manage("/metrics")
                    active = sum(
                        int(line.split()[-1])
                        for line in metrics.splitlines()
                        if line.startswith("llmproxy_worker_active_connections{")
                    )
                    if (
                        active == 97
                        or "llmproxy_curl_fd_rejections_total 0\n" not in metrics
                    ):
                        break
                if "llmproxy_curl_fd_limited 1" in metrics:
                    self.assertRegex(
                        metrics, r"llmproxy_curl_fd_rejections_total [1-9]"
                    )
                else:
                    self.assertEqual(active, 97)
                    self.call()
            finally:
                for client in clients:
                    client.close()
                self.server.resume.set()
            self.assertIn(b"[DONE]", pending.result())
        self.call()
        metrics = self.manage("/metrics")
        self.assertIn("llmproxy_worker_starts_total 4\n", metrics)
        for name in (
            "worker_unexpected_exits",
            "worker_discarded_connections",
            "curl_multi_poll_errors",
            "curl_multi_perform_errors",
        ):
            self.assertIn(f"llmproxy_{name}_total 0\n", metrics)


class Control(ControlFixture):
    def test_isolation(self):
        self.assertEqual(Path(self.admin).stat().st_mode & 0o077, 0)
        self.manage("/health")
        self.manage("/ready")
        self.manage("/admin/config/reload", 404)
        c = Local(self.sock)
        c.request("GET", "/metrics")
        with c.getresponse() as r:
            self.assertNotEqual(r.status, 200)
        self.assertEqual(self.call()["key"], "A")
        self.assertIn("llmproxy_tokens_total 6", self.manage("/metrics"))
        self.assertEqual(self.manage("/admin/usage")["clients"][0]["tokens"], 6)

    def test_rate_limits(self):
        self.client["limits"] = {"requests_per_day": 2, "requests_per_minute": 2}
        self.reload()
        with concurrent.futures.ThreadPoolExecutor(8) as workers:

            def admission(_):
                try:
                    self.call()
                    return True
                except AssertionError as e:
                    if "429" not in str(e):
                        raise
                    return False

            self.assertEqual(sum(workers.map(admission, range(8))), 2)
        self.reload()
        self.call(429)
        self.assertEqual(len(self.server.hits), 2)

    def test_budget(self):
        self.client["limits"] = {"budget_usd_per_day": 0.00003}
        self.reload()
        self.call(429)
        self.call(429, max_tokens=200)
        self.call(max_tokens=10)
        self.assertAlmostEqual(self.manage()["clients"][0]["cost_usd"], 0.000006)
        self.client["limits"] = {"tokens_per_day": 8}
        self.reload()
        self.call(429, max_tokens=10)

    def test_breaker(self):
        self.call(500, status=500)
        self.call(500, status=500)
        self.call(503)
        self.assertEqual(len(self.server.hits), 2)
        self.assertEqual(self.manage()["providers"][1]["breaker"], "open")
        time.sleep(0.35)
        self.call()
        self.assertEqual(self.manage()["providers"][1]["breaker"], "closed")

    def test_rotation(self):
        self.call(429, status=429)
        self.assertEqual(self.call()["key"], "B")
        self.assertEqual(len(self.server.hits), 2)
        self.call(401, status=401)
        self.call(503)
        time.sleep(0.65)
        self.assertEqual(self.call()["key"], "A")

    def test_balancing(self):
        self.routes[0].update(strategy="weighted", weight=4)
        self.routes.append(
            dict(name="second", provider="slow", strategy="weighted", weight=1)
        )
        self.reload()
        for _ in range(50):
            self.call()
        fast = sum(p == "fast" for p, _ in self.server.hits)
        self.assertGreater(fast, 25)
        self.assertLess(fast, 50)
        for r in self.routes:
            r["strategy"] = "latency"
        self.reload()
        self.assertEqual(self.call()["upstream"], "fast")

    def test_atomic(self):
        self.file.write_text("{")
        self.manage("/admin/config/reload", 400, "POST")
        self.assertEqual(self.manage()["generation"], 1)
        self.doc["server"]["unix_socket"] = self.sock + ".new"
        self.reload(409)
        self.doc["server"]["unix_socket"] = self.sock
        with concurrent.futures.ThreadPoolExecutor(1) as ex:
            stream = ex.submit(self.call, stream=True)
            try:
                self.assertTrue(self.server.started.wait(2))
                self.routes[0]["provider"] = "slow"
                self.client["secret"] = "env:ROTATED"
                self.pool["credentials"].reverse()
                self.save()
                self.manage("/admin/config/validate", 200, "POST")
                self.assertEqual(self.call()["key"], "A")
                self.reload()
                self.call(401)
                result = self.call(token="ROTATED")
                self.assertEqual((result["key"], result["upstream"]), ("B", "slow"))
                self.proc.send_signal(signal.SIGHUP)
                time.sleep(0.15)
                self.assertEqual(self.manage()["generation"], 3)
            finally:
                self.server.resume.set()
            self.assertIn(b"[DONE]", stream.result())
        metrics = self.manage("/metrics")
        self.assertRegex(metrics, r"llmproxy_event_scratch_peak_bytes [1-9]\d*")
        self.assertIn("llmproxy_event_scratch_reset_failures_total 0", metrics)

    def test_unpriced_and_ambiguous_limits(self):
        self.client["limits"] = {"budget_usd_per_day": 1}
        self.providers[1].pop("pricing")
        self.reload()
        self.call(429, max_tokens=12)
        self.call(429, max_tokens=12, n=2)
        self.call(429, max_tokens=10, max_completion_tokens=12)
        self.assertEqual(self.server.hits, [])

    def test_reload_missing_secret_and_invalid_settings(self):
        self.client["secret"] = "env:UNSET_TOKEN"
        self.reload(400)
        self.assertEqual(self.call()["key"], "A")
        self.client["secret"] = "env:CLIENT"
        self.providers[1]["breaker"]["failures"] = 0
        self.reload(400)
        self.assertEqual(self.manage()["generation"], 1)
        self.assertEqual(self.manage()["reload_failures"], 2)

    def test_half_open_is_single_flight(self):
        self.call(500, status=500)
        self.call(500, status=500)
        time.sleep(0.35)
        with concurrent.futures.ThreadPoolExecutor(1) as ex:
            probe = ex.submit(self.call, stream=True)
            try:
                self.assertTrue(self.server.started.wait(2))
                self.call(503)
                self.assertEqual(len(self.server.hits), 3)
            finally:
                self.server.resume.set()
            self.assertIn(b"[DONE]", probe.result())
        self.assertEqual(self.manage()["providers"][1]["breaker"], "closed")

    def test_failover_only_within_matching_rules(self):
        self.routes[0].update(strategy="weighted", client="pi")
        self.routes.append(dict(name="second", provider="slow", strategy="weighted"))
        self.reload()
        self.call(500, status=500)
        self.call(500, status=500)
        self.call(503)
        self.assertEqual(len(self.server.hits), 2)
        self.routes[1]["client"] = "pi"
        self.reload()
        self.assertEqual(self.call()["upstream"], "slow")

    def test_drain(self):
        with concurrent.futures.ThreadPoolExecutor(1) as ex:
            pending = ex.submit(self.call, stream=True)
            try:
                self.assertTrue(self.server.started.wait(2))
                self.manage("/admin/drain", 200, "POST")
                self.manage("/ready", 503)
            finally:
                self.server.resume.set()
            self.assertIn(b"[DONE]", pending.result())
        self.assertEqual(self.proc.wait(4), 0)


if __name__ == "__main__":
    unittest.main()
