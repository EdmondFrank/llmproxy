"""No provider traffic. Test the built executable over a private Unix socket."""
import concurrent.futures
import http.client
import http.server
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest

binary = sys.argv.pop(1)
first = b'data: {"token":1}\n\n'
finish = b'data: [DONE]\n\n'
resume = threading.Event()
cancelled = threading.Event()
early = threading.Event()
connections = set()


class Mock(http.server.BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'

    def log_message(self, *args):
        pass

    def do_POST(self):
        connections.add(self.client_address)
        data = self.rfile.read(int(self.headers.get('Content-Length', 0)))
        if self.path == '/v1/big':
            self.send_response(200)
            self.send_header('Content-Length', str(4 << 20))
            self.end_headers()
            self.wfile.write(bytes(range(256)) * 16384)
            return
        if self.path == '/v1/silent':
            self.send_response(200)
            self.send_header('Content-Length', '1')
            self.end_headers()
            self.connection.settimeout(4)
            if not self.connection.recv(1):
                cancelled.set()
            self.close_connection = True
            return
        if self.path == '/v1/stream':
            self.send_response(200)
            self.send_header('Content-Type', 'text/event-stream')
            self.send_header('Content-Length', str(len(first + finish)))
            self.end_headers()
            self.wfile.write(first)
            if resume.wait(3):
                early.set()
            self.wfile.write(finish)
            return
        if self.path in ('/v1/messages?beta=true', '/v1/responses', '/v1/chat/completions') and self.headers.get('X-Client-Request-Id'):
            expected = {'X-Client-Request-Id': 'mock', 'X-Failover-Enabled': 'true',
                        'Content-Type': 'application/json'}
            if self.path.startswith('/v1/messages'):
                expected.update({'X-Api-Key': 'test', 'Anthropic-Version': '2023-06-01',
                                 'Anthropic-Beta': 'test'})
            else:
                expected.update({'Authorization': 'test', 'OpenAI-Beta': 'test'})
            status = 200 if all(self.headers.get(k) == v for k, v in expected.items()) else 400
            self.send_response(status)
            self.send_header('Content-Length', str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return
        status = 429 if self.path == '/v1/limited' else 200
        if self.headers.get('Cookie') or self.headers.get('Authorization') != 'test':
            status = 403
        self.send_response(status)
        self.send_header('Retry-After', '2')
        self.send_header('Content-Length', str(len(data) + int(self.path == '/v1/cut')))
        self.end_headers()
        self.wfile.write(data)
        self.close_connection = self.path == '/v1/cut'

    do_GET = do_POST


class Client(http.client.HTTPConnection):
    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX)
        self.sock.settimeout(5)
        self.sock.connect(path)


def request(target, body=b'{}', method='POST'):
    c = Client('local')
    c.request(method, target, body, {'Authorization': 'test', 'Cookie': 'drop'})
    return c.getresponse()


class Tests(unittest.TestCase):
    def test_stream(self):
        resume.clear()
        try:
            with request('/v1/stream') as r:
                self.assertEqual(r.getheader('Content-Type'), 'text/event-stream')
                self.assertEqual(r.read(len(first)), first)
                self.assertFalse(resume.is_set())
                with request('/v1/models', None, 'GET') as other:
                    self.assertEqual(other.status, 200)
                resume.set()
                self.assertEqual(r.read(), finish)
        finally:
            resume.set()

        self.assertTrue(early.is_set())

    def test_disconnect(self):
        with request('/v1/silent') as response:
            self.assertEqual(response.status, 200)
        self.assertTrue(cancelled.wait(3))

    def test_size_limit(self):
        client = Client('local')
        client.request('POST', '/v1/responses', headers={'Content-Length': '8388609'})
        with client.getresponse() as response:
            self.assertEqual(response.status, 413)

    def test_limit(self):
        with request('/v1/limited') as r:
            self.assertEqual((r.status, r.getheader('Retry-After'), r.read()), (429, '2', b'{}'))

    def test_cut(self):
        with request('/v1/cut') as r:
            with self.assertRaises(http.client.IncompleteRead):
                r.read()

    def test_wrong_socket_mapping(self):
        for header in ('X-Llmproxy-Origin', 'X-Exhub-Origin'):
            c = Client('local')
            c.request('POST', '/v1/responses', b'{}', {header: 'https://other.invalid'})
            with c.getresponse() as response:
                self.assertEqual(response.status, 400)

    def test_bad_path(self):
        with request('https://example.invalid/') as r:
            self.assertEqual(r.status, 400)

    def test_reuse(self):
        connections.clear()
        for _ in range(12):
            with request('/v1/responses') as r:
                self.assertEqual(r.read(), b'{}')
        self.assertLessEqual(len(connections), 4)

    def test_provider_contract(self):
        for target in ('/v1/chat/completions', '/v1/responses', '/v1/messages?beta=true'):
            with self.subTest(target=target):
                headers = {'Content-Type': 'application/json', 'X-Client-Request-Id': 'mock',
                           'X-Failover-Enabled': 'true'}
                if target.startswith('/v1/messages'):
                    headers.update({'X-Api-Key': 'test', 'Anthropic-Version': '2023-06-01',
                                    'Anthropic-Beta': 'test'})
                else:
                    headers.update({'Authorization': 'test', 'OpenAI-Beta': 'test'})
                body = b'{"model":"mock","stream":true}'
                c = Client('local')
                c.request('POST', target, body, headers)
                with c.getresponse() as r:
                    self.assertEqual((r.status, r.read()), (200, body))

    def test_slow_reader(self):
        with request('/v1/big') as r:
            time.sleep(.1)
            with request('/v1/responses') as other:
                self.assertEqual(other.read(), b'{}')
            self.assertEqual(r.read(), bytes(range(256)) * 16384)

    def test_partial_headers_do_not_occupy_workers(self):
        clients = [Client('local') for _ in range(24)]
        try:
            for c in clients:
                c.connect()
                c.sock.sendall(b'POST /v1/responses ')
            with request('/v1/responses') as r:
                self.assertEqual(r.read(), b'{}')
        finally:
            for c in clients:
                c.close()

    def test_body_budget_returns_503(self):
        # 4 loops x eight 8 MiB reservations. No body data is actually sent.
        clients = [Client('local') for _ in range(40)]
        try:
            for c in clients:
                c.request('POST', '/v1/responses', headers={'Content-Length': '8388608'})
            import select
            ready, _, _ = select.select([c.sock for c in clients], [], [], 2)
            self.assertTrue(ready)
            with next(c for c in clients if c.sock in ready).getresponse() as r:
                self.assertEqual(r.status, 503)
        finally:
            for c in clients:
                c.close()

    def test_parallel(self):
        def echo(i):
            body = bytes([i]) * 32768
            with request('/v1/chat/completions', body) as r:
                self.assertEqual(r.status, 200)
                self.assertEqual(r.read(), body)
        with concurrent.futures.ThreadPoolExecutor(8) as pool:
            list(pool.map(echo, range(24)))


with tempfile.TemporaryDirectory(dir='/tmp') as tmp, http.server.ThreadingHTTPServer(('127.0.0.1', 0), Mock) as server:
    threading.Thread(target=server.serve_forever, daemon=True).start()
    path = tmp + '/proxy.sock'
    origin = 'http://127.0.0.1:' + str(server.server_port)
    proc = subprocess.Popen([binary], env={'LLM_SOCKET': path, 'LLM_ORIGIN': origin})
    try:
        for _ in range(200):
            if os.path.exists(path) or proc.poll() is not None:
                break
            time.sleep(.01)
        assert proc.poll() is None and os.stat(path).st_mode & 0o077 == 0
        result = unittest.main(exit=False).result
    finally:
        resume.set()
        proc.terminate()
        try:
            code = proc.wait(8)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
            raise
        server.shutdown()
    assert code == 0 and not os.path.exists(path)
    sys.exit(not result.wasSuccessful())
