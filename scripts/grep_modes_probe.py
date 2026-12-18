"""Ask SmolLM3 questions in the Grep modes and report: did it call grep, how many steps, how long, the answer.
Usage: grep_modes_probe.py OUTDIR [MODEL_URL]   (model server must already be running)"""
import asyncio
import sys
import time
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from codeling.agent import HIDDEN, Model, ask, to_openai
from codeling.locks import Lock

ROOT = Path(__file__).resolve().parent.parent
OUT = Path(sys.argv[1])
URL = sys.argv[2] if len(sys.argv) > 2 else "http://localhost:8091"
# (scope, file, selected lines, question)
CASES = [
    ("file", "codeling/daemon.py", (1, 5), "Which functions in this file handle websocket messages?"),
    ("file", "codeling/agent.py", (1, 5), "Where is the number of retries for malformed tool calls limited?"),
    ("file", "codeling/mcp_server.py", (1, 5), "Which tools does this server expose?"),
    ("codebase", "codeling/agent.py", (1, 5), "Where is text_hash defined and who uses it?"),
    ("codebase", "codeling/app.py", (1, 5), "Which file reads the settings.json file?"),
    ("codebase", "codeling/daemon.py", (1, 5), "Where is the SCOPE constant defined?"),
]


async def main():
    OUT.mkdir(parents=True, exist_ok=True)
    model = Model(URL)
    params = StdioServerParameters(command=sys.executable, args=["-m", "codeling.mcp_server", str(ROOT), str(OUT / "audit.jsonl")])
    async with stdio_client(params) as (r, w), ClientSession(r, w) as s:
        await s.initialize()
        mcp_tools = (await s.list_tools()).tools
        tools = {"file": to_openai(mcp_tools, HIDDEN | {"path", "cursor"}, {"grep", "read_range", "search_symbols"}), "codebase": to_openai(mcp_tools, HIDDEN | {"cursor"}, {"grep", "read_range", "search_symbols"})}
        report = []
        for scope, f, (a, b), q in CASES:
            log, chars = [], 0

            async def emit(text, kind="event", **kw):
                nonlocal chars
                if kind == "stream":
                    chars += len(text)
                elif text.startswith("tool "):
                    log.append(text)

            buf = (ROOT / f).read_text()
            t = time.time()
            ans = await ask(model, s, q, Lock(a, b, "strict"), f, buf, emit, tools=tools[scope], scope=scope)
            report.append(f"## [{scope}] {f}: {q}\ntool calls: {log or 'NONE'}\nstreamed chars: {chars}  seconds: {time.time() - t:.1f}\nanswer: {ans}\n")
            print(report[-1], flush=True)
        (OUT / "report.md").write_text("\n".join(report))

asyncio.run(main())
