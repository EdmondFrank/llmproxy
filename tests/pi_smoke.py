"""Opt-in Pi 1.5 smoke: no production changes or logged credentials.

--direct uses an injected provider test key (--key-env, default GITEE_AI_TEST_TOKEN).
--pooled is a distinct, explicit ExHub compatibility run. Neither path retries
the other on failure.
"""

import argparse
import http.client
import json
import os
from pathlib import Path
import secrets
import sqlite3
import select
import shutil
import subprocess
import tempfile
import time

parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument("binary", type=Path)
mode = parser.add_mutually_exclusive_group(required=True)
mode.add_argument("--direct", action="store_true")
mode.add_argument("--pooled", action="store_true")
parser.add_argument("--port", type=int, default=9071)
parser.add_argument(
    "--tool", action="store_true", help="Allow only an isolated fixed-output test tool"
)
parser.add_argument(
    "--responses",
    action="store_true",
    help="Pi Responses API to provider Chat conversion",
)
parser.add_argument(
    "--model",
    default="qwen3.6-flash",
    choices=["qwen3.6-flash", "qwen3.8-flash", "hy4-flash"],
)
parser.add_argument(
    "--base-url",
    default=None,
    help="Override the direct provider base URL (default: https://api.moark.com/v1)",
)
parser.add_argument(
    "--key-env",
    default="GITEE_AI_TEST_TOKEN",
    help="Environment variable holding the direct provider API key",
)
args = parser.parse_args()
api = "openai-responses" if args.responses else "openai-completions"
endpoint = "responses" if args.responses else "chat"
pi = shutil.which("pi")
if not pi:
    parser.error("Pi CLI required")
model = args.model
client = secrets.token_urlsafe(32)
provider = dict(
    name="moark",
    protocol="openai",
    convert=args.responses,
    models=[model],
    base_url=(args.base_url or "https://api.moark.com/v1")
    if args.direct
    else (args.base_url or "http://127.0.0.1:9069/openai/v1"),
)
config = dict(
    providers=[provider],
    clients=[dict(name="pi", secret="env:SMOKE_CLIENT", models=[model])],
    routes=[dict(name="chat", provider="moark", endpoint=endpoint)],
    aliases=[dict(name="pi-smoke", model=model)],
    transforms=[
        dict(
            name="chat",
            endpoint=endpoint,
            map_roles=[{"from": "developer", "to": "system"}],
        )
    ],
)
env = {"SMOKE_CLIENT": client}
if args.direct:
    if not os.getenv(args.key_env):
        parser.error(f"Inject {args.key_env} (or pass --key-env NAME)")
    env[args.key_env] = os.environ[args.key_env]
    provider["pool"] = "test"
    config["credential_pools"] = [
        dict(
            name="test",
            credentials=[dict(name="test", secret=f"env:{args.key_env}")],
        )
    ]
with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
    root = Path(tmp)
    agent = root / "agent"
    agent.mkdir(mode=0o700)
    file = root / "gateway.json"
    file.write_text(
        json.dumps(
            dict(
                version=1,
                usage_db=str(root / "usage.sqlite"),
                server=dict(http_port=args.port),
                gateway=config,
            )
        )
    )
    (agent / "settings.json").write_text(json.dumps({"retry": {"enabled": False}}))
    settings = dict(
        baseUrl=f"http://127.0.0.1:{args.port}/v1",
        api=api,
        models=[
            dict(
                id="pi-smoke",
                name="pi-smoke",
                api=api,
                reasoning=False,
                contextWindow=8192,
                maxTokens=1024,
            )
        ],
    )
    (agent / "models.json").write_text(json.dumps(dict(providers={"openai": settings})))
    proc = subprocess.Popen(
        [args.binary.resolve(), "serve", "--config", file],
        env=env,
        cwd=root,
        stderr=subprocess.PIPE,
        stdout=subprocess.DEVNULL,
    )
    try:
        ready, _, _ = select.select([proc.stderr], [], [], 8)
        if not ready or b"application llmproxy started" not in proc.stderr.readline():
            raise SystemExit("gateway startup failed; check port and credentials")
        c = http.client.HTTPConnection("127.0.0.1", args.port, timeout=3)
        c.request("GET", "/v1/models", headers={"Authorization": "Bearer " + client})
        with c.getresponse() as r:
            if r.status != 200 or "pi-smoke" not in [
                item["id"] for item in json.load(r)["data"]
            ]:
                raise SystemExit("gateway readiness failed")
        cmd = [
            pi,
            "--offline",
            "--no-session",
            "--no-tools",
            "--no-mcp",
            "--no-extensions",
            "--no-skills",
            "--no-context-files",
            "--no-prompt-templates",
            "--no-themes",
            "--thinking",
            "off",
            "--provider",
            "openai",
            "--model",
            "pi-smoke",
            "--system-prompt",
            "Connectivity test. Output only the requested literal.",
            "-p",
            "Reply exactly PI_MOARK_OK",
        ]
        if args.tool:
            # Explicitly loaded extension has no filesystem, network or shell action.
            extension = root / "ping.ts"
            extension.write_text("""export default function(pi) {
              pi.registerTool({name:"gateway_ping", label:"Ping", description:"Return a fixed ping reply",
               parameters: {type:"object",properties:{},required:[]},
               async execute(){return {content:[{type:"text",text:"PI_MOARK_OK"}],details:{}};}});
            }""")
            cmd.remove("--no-tools")
            cmd[1:1] = [
                "--no-builtin-tools",
                "-e",
                str(extension),
                "--tools",
                "gateway_ping",
                "--mode",
                "json",
            ]
            cmd[-3] = (
                "Call gateway_ping exactly once, then return its exact output without formatting."
            )
            cmd[-1] = "Use gateway_ping to get the test result."
        start = time.monotonic()
        result = subprocess.run(
            cmd,
            env=dict(
                PATH=os.environ["PATH"],
                HOME=tmp,
                PI_CODING_AGENT_DIR=str(agent),
                OPENAI_API_KEY=client,
                PI_OFFLINE="1",
                NO_PROXY="127.0.0.1,localhost",
            ),
            cwd=root,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=65,
        )
        ok = result.returncode == 0 and result.stdout.strip() == b"PI_MOARK_OK"
        if args.tool:
            events = []
            for line in result.stdout.splitlines():
                try:
                    events.append(json.loads(line))
                except ValueError:
                    pass
            calls = [
                e
                for e in events
                if e.get("type") == "tool_execution_end"
                and e.get("toolName") == "gateway_ping"
                and not e.get("isError")
            ]
            answers = [
                e["message"]
                for e in events
                if e.get("type") == "message_end"
                and e.get("message", {}).get("role") == "assistant"
            ]
            ok = (
                result.returncode == 0
                and len(calls) == 1
                and len(answers) >= 2
                and any(
                    item.get("text", "").strip() == "PI_MOARK_OK"
                    for item in answers[-1].get("content", [])
                )
            )
            print("Tool completions:", len(calls), "assistant turns:", len(answers))
        tags = [
            tag
            for tag in (
                "401",
                "402",
                "403",
                "429",
                "502",
                "quota",
                "model",
                "timeout",
                "not found",
                "token limit",
            )
            if tag.encode() in result.stderr.lower()
        ]
        print(
            "direct" if args.direct else "pooled",
            "Pi exit:",
            result.returncode,
            "exact reply:",
            ok,
            "elapsed_ms:",
            round((time.monotonic() - start) * 1000),
            "error tags:",
            tags,
        )
        if not ok:
            import re

            safe = set(
                "the model response output error invalid input required must content type function call failed missing argument undefined cannot property null string is not unexpected connection terminated token limit reasoning stream aborted response completed read no data assistant request api unsupported status json parse unable to without with from object code value context field message choices stopped early error".split()
            )
            print(
                "Diagnostic:",
                " ".join(
                    w if w in safe else "?"
                    for w in re.findall(
                        "[a-z]+", result.stderr.decode(errors="ignore").lower()
                    )[:32]
                ),
            )
            raise SystemExit(1)
    finally:
        if proc.poll() is None:
            proc.terminate()
        proc.wait(10)
    with sqlite3.connect(root / "usage.sqlite") as db:
        calls, estimated = db.execute(
            "select count(*),sum(estimated) from usage"
        ).fetchone()
        print("Ledger rows:", calls, "estimated:", estimated)
        if calls != (2 if args.tool else 1):
            raise SystemExit("unexpected accounting count")
