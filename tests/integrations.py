"""Offline tests for client wrappers, sidecar socket permissions, and TLS verification."""

import http.client
import http.server
import json
import os
from pathlib import Path
import secrets
import shutil
import signal
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import unittest

ROOT = Path(__file__).resolve().parent.parent
BIN = Path(sys.argv.pop(1)).resolve()
WRAPPER = ROOT / "integrations" / "emacs-curl"
DASHBOARD_LOGIN = ROOT / "integrations" / "dashboard-login"


class RecordingHandler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def _reply(self):
        body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        self.server.requests.append((self.path, {k.lower(): v for k, v in self.headers.items()}, body))
        payload = json.dumps(
            {
                "id": "chatcmpl-local",
                "object": "chat.completion",
                "created": 1,
                "model": "test-model",
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": "ok"},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
            }
        ).encode()
        if self.path == "/v1/models":
            payload = json.dumps({"object": "list", "data": []}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    do_GET = _reply
    do_POST = _reply


class FakeEnvless:
    """Executable stand-in for `envless exec --env=... -- CMD ...` injecting a synthetic token."""

    def __init__(self, root: Path):
        self.token = secrets.token_urlsafe(32)
        self.marker = root / "helper-invoked"
        self.script = root / "fake-envless"
        self.script.write_text(
            "#!/bin/sh\n"
            'touch "$HELPER_MARKER" 2>/dev/null || true\n'
            'while [ "$#" -gt 0 ] && [ "$1" != "--" ]; do shift; done\n'
            '[ "$#" -gt 0 ] || exit 64\n'
            "shift\n"
            'export LLMPROXY_EMACS_TOKEN="$FAKE_EMACS_TOKEN"\n'
            'exec "$@"\n'
        )
        self.script.chmod(0o700)

    def env(self, extra=None):
        env = dict(os.environ)
        for k in ("LLMPROXY_EMACS_TOKEN", "ENVLESS_ROOT", "LLMPROXY_ENVLESS_ROOT"):
            env.pop(k, None)
        env.update(
            {
                "LLMPROXY_ENVLESS_BIN": str(self.script),
                "FAKE_EMACS_TOKEN": self.token,
                "HELPER_MARKER": str(self.marker),
            }
        )
        if extra:
            env.update(extra)
        return env


class WrapperTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(dir="/tmp")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        os.chmod(self.root, 0o700)
        self.fake = FakeEnvless(self.root)
        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), RecordingHandler)
        self.server.requests = []
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.base = f"http://127.0.0.1:{self.server.server_port}/v1"

    def run_wrapper(self, args, extra_env=None):
        env = self.fake.env({"LLMPROXY_BASE_URL": self.base})
        if extra_env:
            env.update(extra_env)
        return subprocess.run(
            ["/bin/sh", str(WRAPPER), *args],
            env=env,
            capture_output=True,
            timeout=15,
        )

    def test_models_and_chat_expand_real_token(self):
        p = self.run_wrapper(["models"])
        self.assertEqual(p.returncode, 0, p.stderr.decode(errors="replace"))
        self.assertEqual(self.server.requests[-1][0], "/v1/models")
        self.assertEqual(
            self.server.requests[-1][1].get("authorization"),
            f"Bearer {self.fake.token}",
        )

        body = json.dumps({"model": "test-model", "messages": []})
        marker = "-w(%{size_header})"
        p = self.run_wrapper(
            ["--data-binary", body, marker, f"{self.base}/chat/completions"]
        )
        self.assertEqual(p.returncode, 0, p.stderr.decode(errors="replace"))
        path, headers, sent = self.server.requests[-1]
        self.assertEqual(path, "/v1/chat/completions")
        self.assertEqual(headers.get("authorization"), f"Bearer {self.fake.token}")
        self.assertEqual(json.loads(sent), json.loads(body))

    def test_unsafe_urls_and_scopes_fail_before_helper(self):
        bad_urls = [
            "http://remote.invalid/v1",
            "http://localhost:8080/v1",
            "https://user:pass@example.com/v1",
            "https://example.com/v1?x=1",
            "https://example.com/v1/extra",
            "http://127.0.0.1:8080/v1\n",
            "ftp://127.0.0.1:21/v1",
        ]
        for url in bad_urls:
            with self.subTest(url=url):
                self.fake.marker.unlink(missing_ok=True)
                p = self.run_wrapper(["models"], {"LLMPROXY_BASE_URL": url})
                self.assertEqual(p.returncode, 64, (url, p.stderr))
                self.assertFalse(
                    self.fake.marker.exists(), "secret helper ran for unsafe URL"
                )
        self.fake.marker.unlink(missing_ok=True)
        p = self.run_wrapper(["models"], {"LLMPROXY_EMACS_ENV": "bad;scope"})
        self.assertEqual(p.returncode, 64)
        self.assertFalse(self.fake.marker.exists())

    def test_dashboard_login_rejects_bad_inputs_before_open(self):
        for url in (
            "https://example.com/dashboard",
            "http://127.0.0.1:9072/other",
            "http://127.0.0.1:9072/dashboard ",
        ):
            p = subprocess.run(
                ["/bin/sh", str(DASHBOARD_LOGIN)],
                env=dict(os.environ, LLMPROXY_DASHBOARD_URL=url),
                capture_output=True,
                timeout=10,
            )
            self.assertEqual(p.returncode, 64, (url, p.stderr))
        self.fake.marker.unlink(missing_ok=True)
        p = subprocess.run(
            ["/bin/sh", str(DASHBOARD_LOGIN), "--copy"],
            env=dict(
                self.fake.env(),
                LLMPROXY_DASHBOARD_URL="http://127.0.0.1:9072/dashboard",
                LLMPROXY_DASHBOARD_ENV="bad;scope",
            ),
            capture_output=True,
            timeout=10,
        )
        self.assertEqual(p.returncode, 64)
        self.assertFalse(self.fake.marker.exists())


class UnixDomainClient(http.client.HTTPConnection):
    def __init__(self, path):
        super().__init__("localhost", timeout=6)
        self.path = path

    def connect(self):
        s = socket.socket(socket.AF_UNIX)
        s.settimeout(6)
        s.connect(self.path)
        self.sock = s


class SidecarSocketTests(unittest.TestCase):
    def test_sidecar_requires_owner_only_socket_directory(self):
        for mode in (0o755, 0o777, 0o700):
            with self.subTest(mode=oct(mode)):
                with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
                    d = Path(tmp)
                    os.chmod(d, mode)
                    sock = str(d / "proxy.sock")
                    origin = "http://127.0.0.1:1"
                    proc = subprocess.Popen(
                        [str(BIN)],
                        env={"LLM_SOCKET": sock, "LLM_ORIGIN": origin},
                        stdin=subprocess.DEVNULL,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                    )
                    if mode != 0o700:
                        try:
                            rc = proc.wait(timeout=5)
                        finally:
                            if proc.poll() is None:
                                proc.kill()
                                proc.wait(timeout=5)
                        self.assertNotEqual(rc, 0)
                        self.assertFalse(os.path.exists(sock))
                    else:
                        try:
                            for _ in range(200):
                                if os.path.exists(sock) or proc.poll() is not None:
                                    break
                                time.sleep(0.01)
                            self.assertIsNone(
                                proc.poll(), "sidecar failed to start on 0700 dir"
                            )
                            self.assertEqual(
                                os.stat(sock).st_mode & 0o077, 0
                            )
                        finally:
                            proc.send_signal(signal.SIGTERM)
                            self.assertEqual(proc.wait(timeout=8), 0)
                        self.assertFalse(os.path.exists(sock))


class TlsGatewayTests(unittest.TestCase):
    def start_gateway(self, root, provider_url, extra_env):
        sock = str(root / "gateway.sock")
        cfg = {
            "version": 1,
            "server": {"unix_socket": sock},
            "gateway": {
                "clients": [
                    {"name": "tester", "secret": "env:TEST_CLIENT", "models": ["*"]}
                ],
                "credential_pools": [
                    {
                        "name": "keys",
                        "credentials": [
                            {"name": "primary", "secret": "env:TEST_UPSTREAM"}
                        ],
                    }
                ],
                "providers": [
                    {
                        "name": "tls-upstream",
                        "protocol": "openai",
                        "base_url": provider_url,
                        "models": ["test-model"],
                        "pool": "keys",
                    }
                ],
                "routes": [
                    {"name": "chat", "provider": "tls-upstream", "endpoint": "chat"}
                ],
            },
        }
        cfg_path = root / "gateway.json"
        cfg_path.write_text(json.dumps(cfg))
        cfg_path.chmod(0o600)
        client_token = secrets.token_urlsafe(32)
        upstream_key = secrets.token_urlsafe(32)
        env = {
            k: v
            for k, v in os.environ.items()
            if k.upper()
            not in (
                "CURL_CA_BUNDLE",
                "LLMPROXY_CA_BUNDLE",
                "SSL_CERT_FILE",
                "HTTPS_PROXY",
                "HTTP_PROXY",
                "ALL_PROXY",
            )
        }
        env.update(
            {
                "TEST_CLIENT": client_token,
                "TEST_UPSTREAM": upstream_key,
                "NO_PROXY": "*",
            }
        )
        env.update(extra_env)
        log = (root / "gateway.log").open("wb")
        proc = subprocess.Popen(
            [str(BIN), "serve", "--config", str(cfg_path)],
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=log,
        )

        def cleanup():
            log.close()
            if proc.poll() is None:
                proc.send_signal(signal.SIGTERM)
                try:
                    proc.wait(timeout=8)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=5)

        self.addCleanup(cleanup)
        for _ in range(300):
            if os.path.exists(sock):
                break
            if proc.poll() is not None:
                log.close()
                text = (root / "gateway.log").read_text(errors="replace")[-500:]
                self.fail(f"gateway exited early: {text}")
            time.sleep(0.01)
        self.assertTrue(os.path.exists(sock), "gateway socket not created")
        return sock, client_token, upstream_key

    def chat(self, sock, token):
        c = UnixDomainClient(sock)
        try:
            c.request(
                "POST",
                "/v1/chat/completions",
                json.dumps(
                    {
                        "model": "test-model",
                        "messages": [{"role": "user", "content": "ping"}],
                    }
                ),
                {
                    "Authorization": f"Bearer {token}",
                    "Content-Type": "application/json",
                },
            )
            r = c.getresponse()
            return r.status, r.read()
        finally:
            c.close()

    @unittest.skipIf(
        shutil.which("openssl") is None, "openssl CLI required for self-signed cert fixture"
    )
    def test_self_signed_upstream_requires_trusted_ca(self):
        tmp = tempfile.TemporaryDirectory(dir="/tmp")
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        os.chmod(root, 0o700)
        key, cert = root / "key.pem", root / "cert.pem"
        subprocess.run(
            [
                "openssl",
                "req",
                "-x509",
                "-newkey",
                "rsa:2048",
                "-nodes",
                "-keyout",
                str(key),
                "-out",
                str(cert),
                "-days",
                "1",
                "-subj",
                "/CN=localhost",
                "-addext",
                "subjectAltName=DNS:localhost,IP:127.0.0.1",
            ],
            check=True,
            capture_output=True,
            timeout=20,
        )
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), RecordingHandler)
        server.requests = []
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(str(cert), str(key))
        server.socket = ctx.wrap_socket(server.socket, server_side=True)
        threading.Thread(target=lambda: server.serve_forever(0.02), daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        port = server.server_port

        sock, client_token, _ = self.start_gateway(
            root, f"https://127.0.0.1:{port}/v1", {}
        )
        status, _ = self.chat(sock, client_token)
        self.assertEqual(
            status, 502, "self-signed upstream without trusted CA must fail closed"
        )
        self.assertEqual(
            len(server.requests), 0, "request reached untrusted TLS upstream"
        )

        root2 = Path(tempfile.mkdtemp(dir="/tmp"))
        os.chmod(root2, 0o700)
        self.addCleanup(lambda: shutil.rmtree(root2, ignore_errors=True))
        sock2, client_token2, upstream_key2 = self.start_gateway(
            root2,
            f"https://127.0.0.1:{port}/v1",
            {"LLMPROXY_CA_BUNDLE": str(cert)},
        )
        status, body = self.chat(sock2, client_token2)
        self.assertEqual(status, 200, body[:200])
        self.assertEqual(len(server.requests), 1)
        self.assertEqual(
            server.requests[0][1].get("authorization"),
            f"Bearer {upstream_key2}",
        )
        self.assertNotEqual(upstream_key2, client_token2)


class AiderDeskExtensionTests(unittest.TestCase):
    """Offline regression tests for the AiderDesk extension gateway adapter."""

    def setUp(self):
        node = shutil.which("node")
        if node is None:
            self.skipTest("node is required to import the TypeScript extension")
        self.node = node
        self.node_args = []
        for flag in ("--experimental-strip-types",):
            probe = subprocess.run(
                [node, flag, "-e", ""], capture_output=True, timeout=20
            )
            if probe.returncode == 0:
                self.node_args = [flag]
                break
        else:
            probe = subprocess.run([node, "-e", ""], capture_output=True, timeout=20)
            if probe.returncode != 0:
                self.skipTest("node cannot execute the extension test harness")

    def test_transport_diagnostics(self):
        with tempfile.TemporaryDirectory(dir="/tmp") as directory:
            root = Path(directory)
            pkg = root / "node_modules" / "@ai-sdk" / "openai-compatible"
            pkg.mkdir(parents=True)
            (pkg / "index.js").write_text(
                "exports.createOpenAICompatible = opts => () => opts;"
            )
            script = root / "fake-envless"
            harness = root / "diagnostics.mjs"
            harness.write_text(
                """import assert from 'node:assert/strict';
import { writeFileSync } from 'node:fs';
const mod = await import(process.env.LLMPROXY_EXTENSION_URL);
const chat = new mod.default().getProviders().find(p => p.id === 'llmproxy');
const api = chat.strategy.createLlm({}, {id: 'test-model'});
async function run(cmd, signal) {
  writeFileSync(process.env.LLMPROXY_ENVLESS_BIN,
    '#!/bin/sh\\ncat >/dev/null\\necho private-marker >&2\\n' + cmd, {mode: 0o700});
  const res = await api.fetch(api.baseURL + '/chat/completions', {
    method: 'POST', body: '{}', signal,
  });
  return res.text();
}
await assert.rejects(run('exit 7'), /headers .*connection failed .*exit 7/);
await assert.rejects(run('exit 28'), /headers .*timed out .*exit 28/);
await assert.rejects(run('exit 0'), /incomplete headers/);
await assert.rejects(run('kill -TERM $$'), /terminated by SIGTERM/);
const interim = "printf 'HTTP/1.1 100 Continue\\\\r\\\\n\\\\r\\\\nHTTP/1.1 200 OK\\\\r\\\\n\\\\r\\\\nok'";
assert.equal(await run(interim), 'ok');
const partial = "printf 'HTTP/1.1 200 OK\\\\r\\\\n\\\\r\\\\npartial'; exit 18";
await assert.rejects(run(partial), /response stream .*partial transfer .*exit 18/);
const controller = new AbortController();
const pending = run('exec sleep 10', controller.signal);
setTimeout(() => controller.abort(), 100);
await assert.rejects(pending, {name: 'AbortError'});
"""
            )
            result = subprocess.run(
                [self.node, *self.node_args, str(harness)],
                env={
                    "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                    "HOME": os.environ.get("HOME", directory),
                    "LLMPROXY_ENVLESS_BIN": str(script),
                    "LLMPROXY_AIDERDESK_PACKAGE_JSON": str(root / "package.json"),
                    "LLMPROXY_EXTENSION_URL": (ROOT / "integrations/aiderdesk.ts").as_uri(),
                },
                capture_output=True,
                timeout=8,
            )
            self.assertEqual(result.returncode, 0, result.stderr.decode(errors="replace"))
            self.assertIn(b"llmproxy response stream", result.stderr)
            self.assertNotIn(b"private-marker", result.stderr + result.stdout)

    def test_skips_interim_100_continue_header(self):
        tmp = tempfile.TemporaryDirectory(dir="/tmp")
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        os.chmod(root, 0o700)
        envless = root / "fake-envless"
        envless.write_text(
            "#!/bin/sh\n"
            'while [ "$#" -gt 0 ] && [ "$1" != "--" ]; do shift; done\n'
            '[ "$#" -gt 0 ] || exit 64\n'
            "shift\n"
            'export LLMPROXY_AIDERDESK_TOKEN="synthetic-aiderdesk-token"\n'
            'exec "$@"\n'
        )
        envless.chmod(0o700)
        pkg = root / "node_modules" / "@ai-sdk" / "openai-compatible"
        pkg.mkdir(parents=True)
        (pkg / "index.js").write_text(
            "module.exports.createOpenAICompatible = (options) => (modelId) => ({\n"
            "  doGenerate: async () => {\n"
            "    const messages = [{role: 'user', content: 'x'.repeat(1100000)}];\n"
            "    const res = await options.fetch(options.baseURL + "
            "'/chat/completions', {\n"
            "      method: 'POST',\n"
            "      body: JSON.stringify({model: modelId, messages}),\n"
            "    });\n"
            "    return { status: res.status, text: await res.text() };\n"
            "  },\n"
            "});\n"
        )
        (root / "package.json").write_text('{"name":"fake-aiderdesk","private":true}')
        harness = root / "harness.mjs"
        harness.write_text(
            "const mod = await import(process.env.LLMPROXY_EXTENSION_URL);\n"
            "const providers = new mod.default().getProviders();\n"
            "const chat = providers.find((p) => p.id === 'llmproxy');\n"
            "const model = chat.strategy.createLlm({id: 'llmproxy'}, "
            "{id: 'test-model'});\n"
            "const result = await model.doGenerate({});\n"
            "if (result.status !== 200) throw new Error('status ' + result.status);\n"
            "console.log(result.text);\n"
        )
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), RecordingHandler)
        server.requests = []
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": os.environ.get("HOME", "/tmp"),
            "LLMPROXY_BASE_URL": f"http://127.0.0.1:{server.server_port}/v1",
            "LLMPROXY_ENVLESS_BIN": str(envless),
            "LLMPROXY_AIDERDESK_PACKAGE_JSON": str(root / "package.json"),
            "LLMPROXY_EXTENSION_URL": (
                ROOT / "integrations" / "aiderdesk.ts"
            ).as_uri(),
        }
        p = subprocess.run(
            [self.node, *self.node_args, str(harness)],
            env=env,
            capture_output=True,
            timeout=30,
        )
        self.assertEqual(p.returncode, 0, p.stderr.decode(errors="replace"))
        self.assertEqual(len(server.requests), 1)
        headers, body = server.requests[0][1], server.requests[0][2]
        self.assertEqual(headers.get("expect"), "100-continue")
        self.assertGreater(len(body), 1048576)
        self.assertIn(b"chatcmpl-local", p.stdout)


if __name__ == "__main__":
    unittest.main(verbosity=1)
