import csv
import http.client
import io
import json
import os
import secrets
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

BIN = Path(sys.argv.pop(1)).resolve()
ROW = dict(
    id="a",
    model='=x,"y"',
    provider="legacy",
    date="2026-01-01",
    timestamp="2026-01-01T01:02:03.001Z",
    input_tokens=10,
    output_tokens=5,
    total_tokens=15,
    request_count=4,
    estimated_cost=0.5,
)


class Dashboard(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(dir="/tmp")
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.conf = root / "config.json"
        self.src = root / "history"
        db = root / "ledger"
        cfg = json.loads(
            (Path(__file__).resolve().parents[1] / "config/operations.json").read_text()
        )
        self.logs = Path(str(db) + ".access.jsonl")
        cfg.update(
            access_log=True, usage_db=str(db), admin_socket=str(root / "admin.sock")
        )
        self.conf.write_text(json.dumps(cfg))
        self.db = sqlite3.connect(db)
        self.addCleanup(self.db.close)
        db.chmod(0o600)
        self.db.executescript(
            "pragma journal_mode=WAL;create table usage(ts INTEGER,client TEXT,provider TEXT,model TEXT,input INTEGER,output INTEGER,estimated INTEGER,cost_usd REAL);"
        )
        self.db.executemany(
            "insert into usage values(1769904000,'pi','local','q',?,1,1,NULL)",
            [(i,) for i in range(51)],
        )
        self.db.commit()
        self.rows(ROW)

    def rows(self, *rows):
        self.src.write_text("".join(json.dumps(r) + "\n" for r in rows))

    def cli(self, action="import-exhub", *args, fail=False):
        cmd = [BIN, "usage", action, "--config", self.conf, *args]
        if action in ("verify", "import-exhub"):
            cmd += ["--source", self.src]
        p = subprocess.run(cmd, capture_output=True, timeout=8)
        self.assertEqual(bool(p.returncode), fail, p.stderr[:250])
        return p.stdout

    def test_import(self):
        self.cli("import-exhub", "--dry-run")
        self.assertFalse(
            self.db.execute(
                "select 1 from sqlite_master where name='usage_history'"
            ).fetchall()
        )
        self.cli()
        self.assertEqual(json.loads(self.cli())["action"], "unchanged")
        self.cli("verify")
        extra = dict(ROW, id="b", model="two")
        self.rows(dict(ROW, request_count=7), extra)
        self.cli("verify", fail=True)
        self.cli()
        self.cli("verify")
        self.assertEqual(
            self.db.execute("select sum(requests) from usage_history").fetchone(), (11,)
        )
        self.rows(ROW, extra)
        self.cli(fail=True)
        self.rows(extra)
        self.cli(fail=True)
        self.cli("rollback-exhub")
        self.assertEqual(len(json.loads(self.cli("export"))), 51)
        self.cli()
        self.cli("verify")

    def test_invalid(self):
        self.cli()
        for changes in [
            dict(total_tokens=1),
            dict(input_tokens=-1, total_tokens=4),
            dict(request_count="4"),
            dict(date="2026-02-30", timestamp="2026-02-30T00:00:00Z"),
            dict(estimated_cost=-1),
            dict(timestamp="2026-01-01T01:02:03.Z"),
        ]:
            self.rows(dict(ROW, **changes))
            self.cli(fail=True)
        for r in [dict(ROW, id="b"), dict(ROW, model="b")]:
            self.rows(ROW, r)
            self.cli(fail=True)
        for text in ["", "{"]:
            self.src.write_text(text)
            self.cli(fail=True)
        self.rows(ROW)
        self.cli("verify")

    def start(self):
        self.cli()
        self.logs.write_text(
            "".join(
                json.dumps(
                    dict(
                        ts=1769904000,
                        request_id=f"{i:032x}",
                        outcome="completed" if i else "upstream_error",
                        status=200 if i else 503,
                        model="q",
                        provider="local",
                        client="pi",
                        private_field="fixture-private",
                    )
                )
                + "\n"
                for i in range(52)
            )
            + "partial"
        )
        self.logs.chmod(0o600)
        self.token = secrets.token_urlsafe(36)
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            self.port = s.getsockname()[1]
        self.origin = f"http://127.0.0.1:{self.port}"
        self.headers = {}
        cmd = [BIN, "dashboard", "--config", self.conf, "--port", str(self.port)]
        self.assertNotEqual(
            subprocess.run(cmd, env={}, capture_output=True, timeout=3).returncode, 0
        )
        p = subprocess.Popen(cmd, env={"LLMPROXY_DASHBOARD_TOKEN": self.token})
        self.addCleanup(p.wait, 5)
        self.addCleanup(p.terminate)
        for _ in range(100):
            try:
                self.request("/dashboard")
                return
            except ConnectionRefusedError:
                time.sleep(0.025)
        self.fail("dashboard startup")

    def request(self, path, status=200, body=None, **headers):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        c.request("GET" if body is None else "POST", path, body, self.headers | headers)
        r = c.getresponse()
        data = r.read()
        c.close()
        self.assertEqual(r.status, status, path)
        return r, data

    def test_embedded(self):
        self.cli()
        cfg = json.loads(self.conf.read_text())
        cfg["server"] = {"unix_socket": str(self.conf.parent / "proxy.sock")}
        env = {
            k: secrets.token_hex(24)
            for k in ("LLM_CLIENT_TOKEN", "LOCAL_TOKEN_A", "LOCAL_TOKEN_B")
        }
        args = ["--config", self.conf]

        def check(action, values, valid):
            result = subprocess.run(
                [BIN, "config", action, *args],
                env=values,
                capture_output=True,
                timeout=5,
            )
            self.assertEqual(result.returncode == 0, valid)

        with socket.socket() as reserved:
            reserved.bind(("127.0.0.1", 0))
            self.port = reserved.getsockname()[1]
            cfg["dashboard"] = dict(enabled=True, port=self.port)
            self.conf.write_text(
                json.dumps(dict(cfg, server=dict(http_port=self.port)))
            )
            check("validate", {}, False)
            cfg["dashboard"]["wireguard"] = True
            self.conf.write_text(json.dumps(cfg))
            check("validate", {}, False)
            cfg["dashboard"]["wireguard"] = False
            self.conf.write_text(json.dumps(cfg))
            check("validate", {}, True)
            check("check", env, False)
            check(
                "check", dict(env, LLMPROXY_DASHBOARD_TOKEN=env["LOCAL_TOKEN_A"]), False
            )
            env["LLMPROXY_DASHBOARD_TOKEN"] = secrets.token_hex(24)
            check("check", env, True)
            reserved.listen()
            cmd = [BIN, "serve", *args]
            failed = subprocess.run(cmd, env=env, capture_output=True, timeout=5)
            self.assertNotEqual(failed.returncode, 0)
            self.assertIn(b"DashboardUnavailable", failed.stderr)

        self.headers = {}
        with subprocess.Popen(cmd, env=env) as process:
            try:
                for _ in range(120):
                    try:
                        self.request("/api/usage/summary", 401)
                        break
                    except ConnectionRefusedError:
                        time.sleep(0.025)
                else:
                    self.fail("embedded dashboard startup")
                self.headers = {
                    "Origin": f"http://127.0.0.1:{self.port}",
                    "X-LLM-Dashboard": "login",
                }
                self.request("/api/login", 401, env["LLM_CLIENT_TOKEN"])
                r, data = self.request(
                    "/api/login", body=env["LLMPROXY_DASHBOARD_TOKEN"]
                )
                self.headers = {
                    "Cookie": r.getheader("Set-Cookie").split(";")[0],
                    "X-LLM-Dashboard": json.loads(data)["session"],
                }
                self.request("/api/usage/summary")
                self.request("/api/system/status")

                def metrics():
                    with socket.socket(socket.AF_UNIX) as sock:
                        sock.settimeout(3)
                        sock.connect(cfg["admin_socket"])
                        sock.sendall(
                            b"GET /metrics HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n\r\n"
                        )
                        with sock.makefile("rb") as response:
                            raw = response.read().split(b"\r\n\r\n", 1)[1]
                    return dict(
                        line.split()
                        for line in raw.decode().splitlines()
                        if line.startswith("llmproxy_dashboard_")
                    )

                self.assertGreater(
                    int(metrics()["llmproxy_dashboard_reader_cache_bytes"]), 0
                )
                self.assertEqual(metrics()["llmproxy_dashboard_scratch_bytes"], "0")
                self.request("/api/usage/logs")
                self.request("/api/usage/logs?client=" + "a" * 257, 400)
                self.request("/api/usage/logs")
                stats = metrics()
                self.assertEqual(
                    int(stats["llmproxy_dashboard_scratch_bytes"]), 1 << 20
                )
                self.assertEqual(stats["llmproxy_dashboard_queries_total"], "4")
                self.assertEqual(stats["llmproxy_dashboard_query_errors_total"], "0")
                self.assertEqual(
                    stats["llmproxy_dashboard_query_duration_seconds_count"], "4"
                )
                self.assertGreater(
                    float(stats["llmproxy_dashboard_query_duration_seconds_sum"]), 0
                )
                self.logs.chmod(0o644)
                self.request("/api/usage/logs", 503)
                self.assertEqual(
                    metrics()["llmproxy_dashboard_query_errors_total"], "1"
                )
                self.logs.chmod(0o600)
                self.request("/api/usage/logs")
                self.assertTrue(Path(cfg["server"]["unix_socket"]).is_socket())
            finally:
                process.terminate()
                try:
                    self.assertEqual(process.wait(timeout=5), 0)
                except subprocess.TimeoutExpired:
                    process.kill()
                    raise

    def test_reader_lifecycle(self):
        self.start()
        self.headers = {"Origin": self.origin, "X-LLM-Dashboard": "login"}
        r, data = self.request("/api/login", body=self.token)
        self.headers = {
            "Cookie": r.getheader("Set-Cookie").split(";")[0],
            "X-LLM-Dashboard": json.loads(data)["session"],
        }
        path = "/api/usage/summary"
        ledger = self.conf.parent / "ledger"

        def count():
            return json.loads(self.request(path)[1])[0]["requests"]

        before = count()
        self.db.execute("INSERT INTO usage SELECT * FROM usage LIMIT 1")
        self.assertEqual(count(), before)
        self.db.commit()
        self.assertEqual(count(), before + 1)
        self.assertEqual(
            self.db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone(), (0, 0, 0)
        )
        view = self.db.execute(
            "SELECT sql FROM sqlite_master WHERE name='usage_daily'"
        ).fetchone()[0]
        self.db.execute("DROP VIEW usage_daily")
        self.db.commit()
        self.request(path, 503)
        self.db.execute(view)
        self.db.commit()
        self.assertEqual(count(), before + 1)

        ledger.chmod(0o644)
        self.request(path, 503)
        ledger.chmod(0o600)
        self.assertEqual(count(), before + 1)
        alias = ledger.with_suffix(".alias")
        alias.hardlink_to(ledger)
        self.request(path, 503)
        alias.unlink()
        self.assertEqual(count(), before + 1)
        saved = ledger.with_suffix(".saved")
        ledger.rename(saved)
        ledger.symlink_to(saved)
        self.request(path, 503)
        ledger.unlink()
        self.request(path, 503)
        saved.rename(ledger)
        self.assertEqual(count(), before + 1)

        # Use rollback journals for replacement: never orphan live WAL sidecars.
        ledger.chmod(0o644)
        self.request(path, 503)
        ledger.chmod(0o600)
        self.assertEqual(
            self.db.execute("PRAGMA journal_mode=DELETE").fetchone()[0], "delete"
        )
        replacement = ledger.with_suffix(".next")
        other = sqlite3.connect(replacement)
        try:
            replacement.chmod(0o600)
            self.db.backup(other)
            other.execute("INSERT INTO usage SELECT * FROM usage LIMIT 1")
            other.commit()
        finally:
            other.close()
        self.db.close()
        self.assertEqual(count(), before + 1)
        replacement.replace(ledger)
        self.assertEqual(count(), before + 2)

    def test_access(self):
        self.start()
        path = "/api/usage/summary"
        self.request(path, 401)
        self.request("/api/usage/logs", 401)
        self.request(path, 403, Host="invalid")
        self.headers = {"Origin": self.origin, "X-LLM-Dashboard": "login"}
        self.request("/api/login", 401, "wrong")
        self.request("/api/login", 403, self.token, Origin="http://invalid")
        r, data = self.request("/api/login", body=self.token)
        cookie = r.getheader("Set-Cookie")
        self.assertTrue("HttpOnly" in cookie and "SameSite=Strict" in cookie)
        self.headers = {"Cookie": cookie.split(";")[0]}
        self.request(path, 401)
        self.headers["X-LLM-Dashboard"] = json.loads(data)["session"]
        self.request("/admin/drain", 403, "")
        self.request("/api/migration/status")
        self.request("/api/usage/models?start=2026-02-30", 400)
        self.request(path + "?source=no", 400)

        def get(route):
            return json.loads(self.request("/api/usage/" + route)[1])

        logs = get("logs")
        self.assertEqual(len(logs), 51)
        self.assertNotIn("private_field", logs[0])
        self.assertEqual(logs[0]["request_id"], f"{51:032x}")
        self.assertEqual(get("logs?offset=50")[-1]["status"], 503)
        self.assertEqual(
            len(
                get(
                    "logs?status=503&outcome=upstream_error&client=pi&model=q&provider=local"
                )
            ),
            1,
        )
        self.assertEqual(get("logs?request_id=" + logs[0]["request_id"]), logs[:1])
        self.assertEqual(get("logs?start=2027-01-01"), [])
        self.request("/api/usage/logs?offset=-1", 400)
        self.logs.chmod(0o644)
        self.request("/api/usage/logs", 503)
        self.logs.chmod(0o600)
        self.assertEqual(get("logs"), logs)
        archive = Path(str(self.logs) + ".1")
        self.logs.rename(archive)
        self.logs.write_text("{malformed}\n")
        self.logs.chmod(0o600)
        self.assertEqual(get("logs"), logs)
        self.logs.unlink()
        self.logs.symlink_to(self.src)
        self.request("/api/usage/logs", 503)
        s = get("summary")[0]
        self.assertEqual(
            (s["requests"], s["tokens"], s["priced"], s["estimated"], s["legacy"]),
            (55, 1341, 4, 51, 4),
        )
        self.assertIsNone(get("summary?client=pi")[0]["cost"])
        self.assertEqual(get("summary?source=exhub&provider=legacy")[0]["requests"], 4)
        self.assertEqual(get("summary?model=q")[0]["requests"], 51)
        for unit in ["day", "week", "month"]:
            self.assertEqual(len(get("trends?unit=" + unit)), 2)
        self.assertEqual(
            [r["input"] for r in get("requests") + get("requests?offset=50")],
            list(reversed(range(51))),
        )
        self.assertEqual(get("requests?source=exhub"), [])
        self.assertEqual(get("export"), json.loads(self.cli("export")))
        rows = list(
            csv.DictReader(
                io.StringIO(self.request("/api/usage/export?format=csv")[1].decode())
            )
        )
        self.assertEqual(rows[-1]["model"], "'" + ROW["model"])
        self.request("/api/logout", body="")
        self.request(path, 401)

    @unittest.skipUnless(os.getenv("DASHBOARD_BROWSER"), "optional Chrome smoke")
    def test_browser(self):
        self.start()
        subprocess.run(
            ["node", Path(__file__).with_suffix(".mjs"), self.origin],
            input=self.token.encode(),
            check=True,
            timeout=60,
        )


if __name__ == "__main__":
    unittest.main()
