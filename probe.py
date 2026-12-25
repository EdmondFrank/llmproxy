"""Optional real HTTPS checks. No proxy credentials, prompts or response bodies logged."""

import http.client
import os
import socket
import subprocess
import sys
import tempfile
import time


class Client(http.client.HTTPConnection):
    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX)
        self.sock.settimeout(18)
        self.sock.connect(path)


for origin in (
    "https://api.moark.com",
    "https://api.openai.com",
    "https://api.anthropic.com",
):
    with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
        path = tmp + "/probe.sock"
        proc = subprocess.Popen(
            [sys.argv[1]], env={"LLM_SOCKET": path, "LLM_ORIGIN": origin}
        )
        try:
            for _ in range(200):
                if os.path.exists(path):
                    break
                time.sleep(0.01)
            client = Client("localhost")
            client.request("GET", "/v1/models", headers={"x-llmproxy-origin": origin})
            with client.getresponse() as response:
                print(
                    origin,
                    response.status,
                    response.reason == "Upstream",
                    response.getheader("Content-Type", "").startswith(
                        "application/json"
                    ),
                )
                response.read(1024)
        except (OSError, http.client.HTTPException) as exc:
            print(origin, type(exc).__name__)
        finally:
            proc.terminate()
            proc.wait(10)
