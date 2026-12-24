"""Run from ExHub root. Local transport baseline only, not an end-to-end comparison."""
import http.server
import os
import pathlib
import subprocess
import threading


class Mock(http.server.BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'
    def log_message(self, *args):
        pass

    def do_GET(self):
        self.send_response(200)
        self.send_header('Content-Length', '65536')
        self.end_headers()
        self.wfile.write(b'x' * 65536)


with http.server.ThreadingHTTPServer(('127.0.0.1', 0), Mock) as server:
    threading.Thread(target=server.serve_forever, daemon=True).start()
    subprocess.run(['mix', 'run', '--no-start', str(pathlib.Path(__file__).with_suffix('.exs'))],
                   env=dict(os.environ, MIX_ENV='test', MOCK_PORT=str(server.server_port)), check=True)
    server.shutdown()
