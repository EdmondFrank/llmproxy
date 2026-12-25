"""Standalone ReleaseSafe qualification: private sockets and loopback only."""

import argparse
import socket
import http.client
import asyncio as aio
import json
from pathlib import Path
import secrets
import sqlite3
import subprocess
import tempfile
from time import monotonic as now
from math import ceil

BIN = Path(__file__).resolve().parents[1] / "zig-out/bin/llmproxy"
TOKEN = secrets.token_hex(24)
EVENT = b'data: {"choices":[{"index":0,"delta":{"content":"ok"}}]}\n\n'
END = b'data: {"choices":[],"usage":{"prompt_tokens":2,"completion_tokens":1}}\n\ndata: [DONE]\n\n'
BLOCK = EVENT.replace(b"ok", b"x" * 8192)


def percentile(values, p=0.95):
    if values:
        return round(1000 * sorted(values)[ceil(p * len(values)) - 1], 2)


class Fixture:
    active = peak = hits = 0

    def __init__(self):
        self.cancelled = []
        self.starts = {}

    async def serve(self, r, w):
        try:
            head = await r.readuntil(b"\r\n\r\n")
            length = int(head.lower().split(b"content-length: ")[1].splitlines()[0])
            data = json.loads(await r.readexactly(length))
            case = data["case"]
            self.hits += 1
            self.active += 1
            self.peak = max(self.active, self.peak)
            try:
                code = case if case in ("429", "503") else "200"
                w.write(
                    f"HTTP/1.1 {code} Mock\r\nContent-Type: text/event-stream\r\nConnection: close\r\n".encode()
                )
                if case == "cut":
                    w.write(b"Content-Length: 9999\r\n")
                w.write(b"\r\n" + EVENT)
                await w.drain()
                if case == "cancel":
                    await aio.wait_for(r.read(), 3)
                    self.cancelled.append(now() - self.starts[data["i"]])
                    return
                if case in ("slow", "large"):
                    for _ in range(512):
                        w.write(BLOCK)
                        await w.drain()
                if case in ("wave", "stream", "drain"):
                    for _ in range(10):
                        await aio.sleep(0.15 if case == "wave" else 0.01)
                        w.write(EVENT)
                        await w.drain()
                if case not in ("missing", "cut", "429", "503"):
                    w.write(END)
                await w.drain()
            finally:
                self.active -= 1
        except (ConnectionError, aio.IncompleteReadError, TimeoutError):
            pass
        finally:
            w.close()


async def request(sock, case, i):
    start = now()
    r, w = await aio.open_unix_connection(sock)
    try:
        data = json.dumps(
            dict(
                case=case,
                i=i,
                model="mock",
                stream=True,
                messages=[dict(role="user", content="ok")],
            )
        ).encode()
        w.write(
            f"POST /v1/chat/completions HTTP/1.1\r\nHost: localhost\r\nAuthorization: Bearer {TOKEN}\r\nContent-Type: application/json\r\nContent-Length: {len(data)}\r\n\r\n".encode()
            + data
        )
        head = await r.readuntil(b"\r\n\r\n")
        code = head.split()[1].decode()
        if code != "200":
            return (code == case, None, now() - start)
        first = None
        size = 0
        tail = b""
        while True:
            line = await r.readline()
            if not line or not int(line, 16):
                break
            part = await r.readexactly(int(line, 16))
            await r.readexactly(2)
            size += len(part)
            tail = (tail + part)[-512:]
            if first is None and size >= len(EVENT):
                first = now() - start
                if case == "cancel":
                    fixture.starts[i] = now()
                    return True, first, first
            if case == "slow":
                await aio.sleep(max(0, start + size / (2 << 20) - now()))
        if case in ("cut", "missing"):
            print(case, "http_complete", bool(line), "error_event", b"error" in tail)
            ok = (
                first is not None
                and b"[DONE]" not in tail
                and (not line or b"error" in tail)
            )
        else:
            ok = tail.endswith(END) and size == len(EVENT) * (
                11 if case in ("wave", "stream", "drain") else 1
            ) + len(END) + (512 * len(BLOCK) if case in ("slow", "large") else 0)
        return ok, first, now() - start
    finally:
        w.close()


def rss(pid):
    return round(
        int(subprocess.check_output(["ps", "-o", "rss=", "-p", str(pid)])) / 1024, 1
    )


async def dashboard_load(file, stop, access_log, embedded=None):
    if embedded:
        port, token = embedded
    else:
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        token = secrets.token_urlsafe(36)

    def query(path, headers, body=None):
        c = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
        c.request("POST" if body else "GET", "/api/" + path, body, headers)
        r = c.getresponse()
        data = r.read()
        c.close()
        assert r.status == 200
        return r, json.loads(data)

    dashboard = None
    if not embedded:
        dashboard = subprocess.Popen(
            [BIN, "dashboard", "--config", file, "--port", str(port)],
            env=dict(LLMPROXY_DASHBOARD_TOKEN=token),
        )
    try:
        await aio.sleep(0.2)
        r, data = query(
            "login",
            {"Origin": f"http://127.0.0.1:{port}", "X-LLM-Dashboard": "login"},
            token,
        )
        hdr = {
            "X-LLM-Dashboard": data["session"],
            "Cookie": r.getheader("Set-Cookie").split(";")[0],
        }
        routes = ["summary", "trends", "models", "requests"]
        if access_log:
            routes.append("logs")
        n = 0
        while not stop.is_set():
            await aio.to_thread(
                query,
                "usage/" + routes[n % len(routes)],
                hdr,
            )
            n += 1
            await aio.sleep(0.04)
        print(
            "queries",
            n,
            "dashboard MiB",
            rss(dashboard.pid) if dashboard else "embedded",
        )
        assert n > 0
    finally:
        if dashboard:
            dashboard.terminate()
            dashboard.wait(5)


async def run(root, port, waves, dashboard, access_log, embedded, concurrency):
    sock = str(root / "data.sock")
    db = root / "usage.sqlite"
    file = root / "config.json"
    provider = dict(
        name="local",
        base_url=f"http://127.0.0.1:{port}/v1",
        protocol="openai",
        models=["mock"],
        transport=dict(max_connections=640),
        breaker=dict(failures=20),
        pool="local",
    )
    gateway = dict(
        providers=[provider],
        credential_pools=[
            dict(
                name="local",
                credentials=[
                    dict(name="test", secret="env:UPSTREAM"),
                    dict(name="backup", secret="env:BACKUP"),
                ],
            )
        ],
        clients=[dict(name="test", models=["mock"], secret="env:CLIENT")],
        routes=[dict(name="test", provider="local")],
    )
    admin = str(root / "admin.sock")
    ui = None
    env = dict(
        CLIENT=TOKEN, UPSTREAM=secrets.token_hex(24), BACKUP=secrets.token_hex(24)
    )
    if embedded:
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            ui = (listener.getsockname()[1], secrets.token_hex(32))
        env["LLMPROXY_DASHBOARD_TOKEN"] = ui[1]
    file.write_text(
        json.dumps(
            dict(
                version=1,
                server=dict(unix_socket=sock),
                admin_socket=admin,
                dashboard=dict(enabled=embedded, port=ui[0] if ui else 9072),
                usage_db=str(db),
                access_log=access_log,
                gateway=gateway,
            )
        )
    )
    proc = subprocess.Popen(
        [BIN, "serve", "--config", file],
        env=env,
    )
    samples = []

    async def sample():
        while proc.poll() is None:
            try:
                samples.append(await aio.to_thread(rss, proc.pid))
            except (ValueError, subprocess.CalledProcessError):
                break
            await aio.sleep(0.1)

    expected = failed = 0

    async def batch(case, n, repeats=1):
        nonlocal expected, failed
        fixture.hits = fixture.peak = 0
        samples.clear()
        start = now()
        results = []
        for _ in range(repeats):
            pending = aio.gather(
                *(aio.wait_for(request(sock, case, i), 12) for i in range(n)),
                return_exceptions=True,
            )
            if case == "drain":
                await aio.sleep(0.05)
                proc.terminate()
            results.extend(await pending)
        elapsed = now() - start
        good = [v for v in results if isinstance(v, tuple) and v[0]]
        first = [v[1] for v in good if v[1] is not None]
        total = [v[2] for v in good]
        if case == "cancel":
            await aio.sleep(1)
            print(
                "cancelled within 1s",
                sum(t <= 1 for t in fixture.cancelled),
                "p95_ms",
                percentile(fixture.cancelled),
            )
            failed += n - sum(t <= 1 for t in fixture.cancelled)
        elif case not in ("429", "503", "cut", "missing"):
            expected += len(good)
        failed += len(results) - len(good) + abs(fixture.hits - len(results))
        print(
            case,
            len(good),
            len(results),
            fixture.hits,
            fixture.peak,
            round(len(good) / elapsed, 1),
            percentile(first, 0.5),
            percentile(first),
            percentile(total, 0.5),
            percentile(total),
            max(samples, default=None),
            flush=True,
        )

    stop = aio.Event()
    queries = None
    monitor = None
    try:
        for _ in range(200):
            if Path(sock).exists():
                break
            await aio.sleep(0.01)
        if dashboard or embedded:
            src = root / "history"
            src.write_text(
                json.dumps(
                    dict(
                        model="old",
                        provider="mock",
                        id="one",
                        input_tokens=1,
                        output_tokens=1,
                        total_tokens=2,
                        estimated_cost=0,
                        request_count=1,
                        date="2026-01-01",
                        timestamp="2026-01-01T00:00:00Z",
                    )
                )
                + "\n"
            )
            subprocess.run(
                [BIN, "usage", "import-exhub", "--config", file, "--source", src],
                check=True,
                stdout=subprocess.DEVNULL,
            )
            queries = aio.create_task(dashboard_load(file, stop, access_log, ui))
        print("start MiB", rss(proc.pid))
        monitor = aio.create_task(sample())
        print("case passed total hits peak rps first50 first95 end50 end95 peakMiB")
        await batch("small", 1, 100)
        for n in (16, 64):
            await batch("stream", n, 4)
        for wave in range(waves):
            if queries and queries.done():
                await queries
                raise RuntimeError("dashboard stopped early")
            await batch("wave", concurrency)
            if fixture.peak != concurrency:
                failed += 1
            if (wave + 1) % 10 == 0:
                print("wave checkpoint", wave + 1, "MiB", rss(proc.pid))
        await batch("large", 8)
        await batch("slow", 16)
        await batch("cancel", 32)
        for case in ("429", "503", "cut", "missing"):
            await batch(case, 1)
        await batch("recovery", 24)
        await aio.sleep(2)
        print("idle MiB", rss(proc.pid))
        stop.set()
        if queries:
            await queries
            queries = None
        reader, writer = await aio.open_unix_connection(admin)
        try:
            writer.write(
                b"GET /metrics HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n\r\n"
            )
            await writer.drain()
            metrics = await aio.wait_for(reader.read(), 5)
        finally:
            writer.close()
            await writer.wait_closed()
        assert b" 200 " in metrics.splitlines()[0]
        lines = metrics.splitlines()
        for line in lines:
            if line.startswith(
                (
                    b"llmproxy_worker_",
                    b"llmproxy_curl_",
                    b"llmproxy_event_scratch_",
                    b"llmproxy_access_log_dropped_total",
                )
            ):
                print(line.decode())
        if b"llmproxy_worker_starts_total 4" not in lines:
            failed += 1
        if concurrency >= 500 and b"llmproxy_curl_fd_limited 0" not in lines:
            failed += 1
        for name in (
            "worker_unexpected_exits",
            "worker_discarded_connections",
            "curl_multi_poll_errors",
            "curl_multi_perform_errors",
            "curl_fd_rejections",
            "access_log_dropped",
        ):
            if f"llmproxy_{name}_total 0".encode() not in lines:
                failed += 1
        await batch("drain", 16)
        if await aio.to_thread(proc.wait, 10) != 0:
            failed += 1
    finally:
        if monitor:
            monitor.cancel()
        if proc.poll() is None:
            proc.terminate()
            proc.wait(10)
        stop.set()
        if queries:
            await queries
    with sqlite3.connect(db) as conn:
        stats = conn.execute(
            "select count(*),sum(estimated),sum(input),sum(output) from usage"
        ).fetchone()
    if access_log:
        from collections import Counter

        files = list(root.glob("usage.sqlite.access.jsonl*"))
        outcomes = Counter()
        for f in files:
            assert f.stat().st_size <= 4 << 20 and not f.stat().st_mode & 0o077
            with f.open() as lines:
                for line in lines:
                    outcomes[json.loads(line)["outcome"]] += 1
        print("access", len(files), dict(outcomes))
        assert 1 <= len(files) <= 5
        if len(files) < 5:
            assert outcomes == Counter(
                completed=expected, cancelled=32, interrupted=2, upstream_error=2
            )
    print("ledger", stats, "expected rows", expected)
    return int(bool(failed or stats != (expected, 0, expected * 2, expected)))


async def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--waves", type=int, default=2, help="number of streaming waves"
    )
    ui = parser.add_mutually_exclusive_group()
    ui.add_argument("--dashboard", action="store_true")
    ui.add_argument("--embedded-dashboard", action="store_true")
    parser.add_argument(
        "--concurrency",
        type=int,
        default=500,
        help="concurrent streams per wave (1-640)",
    )
    parser.add_argument("--access-log", action="store_true")
    args = parser.parse_args()
    if not 1 <= args.concurrency <= 640:
        parser.error("--concurrency must be 1-640")
    if args.waves < 1:
        parser.error("--waves must be positive")
    with tempfile.TemporaryDirectory(dir="/tmp") as root:
        async with await aio.start_server(
            fixture.serve, "127.0.0.1", 0, backlog=1024
        ) as server:
            return await run(
                Path(root),
                server.sockets[0].getsockname()[1],
                args.waves,
                args.dashboard,
                args.access_log,
                args.embedded_dashboard,
                args.concurrency,
            )


if __name__ == "__main__":
    fixture = Fixture()
    raise SystemExit(aio.run(main()))
