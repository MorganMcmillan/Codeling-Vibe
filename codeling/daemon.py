"""PC daemon: owns the repo, the MCP tool server (as a subprocess), the agent loop and git.
Frontends (the TUI today, a phone later) connect over a websocket and exchange small JSON messages.
The frontend owns the text buffers; the daemon is stateless apart from running prompts, so a prompt carries its own text.
Messages carry a `ref` naming the editor view they belong to, so replies find the right view.
Usage: python -m codeling.daemon ROOT [--port 8765] [--model http://localhost:8080]"""
import argparse
import asyncio
import json
import subprocess
import sys
import threading
import tempfile
from fnmatch import fnmatch
from pathlib import Path

import httpx
import websockets
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from codeling.cloud import CloudModel
from codeling.agent import HIDDEN, STRICT_HIDDEN, Model, ask, run_agent, to_openai
from codeling.index import Index
from codeling.locks import Lock, text_hash
from codeling.version import code_stamp

SCOPE = ("*.py", "docs/*")  # files a user save or a proposal may touch


class Daemon:
    def __init__(self, root, model):
        self.root, self.model = Path(root).resolve(), model
        self.local = model  # what to go back to when the cloud model is deselected
        self.audit = Path(tempfile.mkdtemp()) / "audit.jsonl"
        self.stamp = code_stamp()  # taken at startup: tells a frontend if this process predates the code on disk
        self.index = Index()  # in memory: rebuilt from the files, never written into the project
        self.index_lock = threading.Lock()
        self.forces: dict[str, asyncio.Event] = {}  # per running prompt: set = "stop thinking and act now"
        self.tasks: dict[str, asyncio.Task] = {}  # running prompts by ref, so they can be cancelled

    def git(self, *args):
        return subprocess.run(["git", "-C", str(self.root), *args], capture_output=True, text=True)

    def commit(self, path, summary) -> str:
        if self.git("rev-parse", "--is-inside-work-tree").returncode:
            return "(not a git repo, no commit)"
        if self.git("switch", "codeling/scratch").returncode:
            self.git("switch", "-c", "codeling/scratch")
        self.git("add", path)
        r = self.git("commit", "-m", f"codeling: {summary}")
        return "committed on codeling/scratch" if r.returncode == 0 else r.stderr.strip()[:100]

    def safe(self, rel):
        p = (self.root / rel).resolve()
        if not p.is_relative_to(self.root) or not any(fnmatch(rel, g) for g in SCOPE):
            raise ValueError(f"not_allowed_path: {rel}")
        return p

    def new_name(self, rel):
        """A path for a file the user is creating or renaming to: .py is added if there is no extension; it must not exist yet."""
        rel = rel.strip().lstrip("/")
        if rel and "." not in Path(rel).name:
            rel += ".py"
        if not rel.endswith(".py") or Path(rel).name == ".py":
            raise ValueError("a file name must end in .py (that is all the file list shows)")
        p = self.safe(rel)
        if p.exists():
            raise ValueError(f"{rel} already exists")
        return rel, p

    def listing(self):
        return sorted(str(p.relative_to(self.root)) for p in self.root.rglob("*.py") if ".venv" not in p.parts)

    async def serve(self, ws):
        await ws.send(json.dumps({"type": "hello", "stamp": self.stamp, "root": str(self.root)}))
        params = StdioServerParameters(command=sys.executable, args=["-m", "codeling.mcp_server", str(self.root), str(self.audit)])
        async with stdio_client(params) as (r, w), ClientSession(r, w) as session:
            await session.initialize()
            mcp_tools = (await session.list_tools()).tools
            only = {"replace": {"edit_range"}, "insert": {"insert_after"}, "delete": {"delete_lines"}}  # what each edit mode lets the model use
            tools = {(m, e): to_openai(mcp_tools, STRICT_HIDDEN if m == "strict" else HIDDEN, names) for m in ("strict", "highlight") for e, names in only.items()}
            async def send(**m):
                try:
                    await ws.send(json.dumps(m))
                except websockets.ConnectionClosed:  # the client left while a reply was on its way: nothing to tell
                    pass

            try:
                async for raw in ws:
                    m = json.loads(raw)
                    if m["type"] == "prompt":
                        self.tasks[m["ref"]] = asyncio.create_task(self.prompt(m, session, tools, send))  # a task, so Stop can arrive meanwhile
                    elif m["type"] == "force":
                        if ev := self.forces.get(m["ref"]):
                            ev.set()
                    elif m["type"] == "cancel":
                        if t := self.tasks.get(m["ref"]):
                            t.cancel()
                    else:
                        try:
                            await self.handle(m, send)
                        except Exception as e:  # keep the connection alive; report to the UI
                            await send(type="error", ref=m.get("ref"), text=f"{type(e).__name__}: {e}")
            except websockets.ConnectionClosed:  # the TUI quit or was killed; websockets raises this when no close frame arrived
                print("client disconnected", flush=True)
            finally:
                for t in self.tasks.values():
                    t.cancel()

    def context(self, m, lock, buffer):
        """What the model sees besides the selected lines: "index" (default, the project index), "file" (this file only) or "none"."""
        kind = m.get("context", "index")
        if kind == "index":
            with self.index_lock:
                self.index.update(self.root)  # incremental: only files whose content changed are parsed
                return self.index.context_for(m["path"], buffer, lock.start, lock.end, m["prompt"])
        return "" if kind == "none" else None  # None: the agent's own same-file block

    async def prompt(self, m, session, tools, send):
        ref = m["ref"]
        self.forces[ref] = force = asyncio.Event()

        async def emit(s, kind="event", **extra):
            await send(type=kind, ref=ref, text=s, **extra)

        try:
            lock = Lock(m["start"], m["end"], m["mode"])
            buffer = m.get("text") or self.safe(m["path"]).read_text()  # the editor buffer, saved or not
            ctx = await asyncio.to_thread(self.context, m, lock, buffer)
            if m.get("edit") == "ask":  # a question: answer it, never propose an edit
                answer = await ask(self.model, session, m["prompt"], lock, m["path"], buffer, emit, think=m.get("think", False), force=force, ctx=ctx)
                return await send(type="answer", ref=ref, text=answer or "(the model gave no answer)")
            fmt = m.get("format", "tool")  # "block": the model replies with a code block and Codeling makes the edit_range call (replace and insert modes)
            kind = "replace" if fmt == "block" and m.get("edit", "replace") in ("replace", "insert") else m.get("edit", "replace")
            p = await run_agent(self.model, session, tools[m["mode"], kind], m["prompt"], lock, m["path"], buffer, emit,
                                think=m.get("think", False), edit=m.get("edit", "replace"), force=force, fail_limit=m.get("attempts", 2), ctx=ctx, fmt=fmt)
            await (send(type="proposal", ref=ref, **p) if p else send(type="no_proposal", ref=ref))
        except asyncio.CancelledError:
            await send(type="cancelled", ref=ref)
        except httpx.ConnectError:
            await send(type="error", ref=ref, text=f"Can't reach the model at {getattr(self.model, 'url', '?')}. Start llama-server, then press Up and Enter to retry.")
        except Exception as e:
            await send(type="error", ref=ref, text=f"{type(e).__name__}: {e}")
        finally:
            self.tasks.pop(ref, None)
            self.forces.pop(ref, None)

    async def handle(self, m, send):
        t, ref = m["type"], m.get("ref")
        if t == "files.get":
            await send(type="files", files=self.listing())
        elif t == "model.use":  # the TUI picked a cloud model (with its key, kept only in memory here) or went back to the local one
            self.model = CloudModel(m["key"], m["cloud"]) if m.get("cloud") else self.local
            await send(type="event", ref=ref, text=f"model: {m['cloud'] or 'local'}")
        elif t == "file.create":
            rel, p = self.new_name(m["path"])
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text("")
            self.commit(rel, f"create {rel}")
            await send(type="files", files=self.listing())
            await send(type="created", path=rel)
        elif t == "file.rename":
            old = self.safe(m["path"])
            if not old.is_file():
                raise ValueError(f"{m['path']} does not exist")
            rel, p = self.new_name(m["new_path"])
            p.parent.mkdir(parents=True, exist_ok=True)
            old.rename(p)
            self.git("add", "-A", "--", m["path"])  # record the old name as gone; commit() adds the new one
            self.commit(rel, f"rename {m['path']} -> {rel}")
            await send(type="files", files=self.listing())
            await send(type="renamed", path=m["path"], new_path=rel)
        elif t == "file.get":
            text = self.safe(m["path"]).read_text()
            await send(type="file", ref=ref, path=m["path"], text=text, hash=text_hash(text))
        elif t == "audit.get":
            rows = self.audit.read_text().splitlines() if self.audit.exists() else []
            await send(type="audit", ref=ref, rows=[json.loads(x) for x in rows][-50:])
        elif t == "file.save":
            path, text = m["path"], m["text"]
            p = self.safe(path)
            if text_hash(p.read_text()) != m["disk_hash"]:
                return await send(type="error", ref=ref, text=f"stale: {path} changed on disk since you opened it; reopen it first")
            try:
                compile(text, path, "exec")
            except SyntaxError as e:
                if m.get("source") == "proposal":  # proposals may never write broken code; a person saving their own work may
                    return await send(type="error", ref=ref, text=f"not saved: syntax_error line {e.lineno}: {e.msg}")
                await send(type="event", ref=ref, text=f"saved with a syntax error (line {e.lineno}: {e.msg})")
            p.write_text(text)
            await send(type="saved", ref=ref, path=path, hash=text_hash(text), commit=self.commit(path, m.get("summary", "edit")))


async def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("root")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--model", default="http://localhost:8080")
    a = ap.parse_args()
    d = Daemon(a.root, Model(a.model))
    async with websockets.serve(d.serve, "localhost", a.port):
        print(f"codeling daemon on ws://localhost:{a.port}, root {d.root}", flush=True)
        await asyncio.Future()


if __name__ == "__main__":
    asyncio.run(main())
