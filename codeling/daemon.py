"""PC daemon: owns the repo, the MCP tool server (as a subprocess), the agent loop and git.
Frontends (the TUI today, a phone later) connect over a websocket and exchange small JSON messages.
The frontend owns the text buffers; the daemon is stateless apart from running prompts, so a prompt carries its own text.
Messages carry a `ref` naming the editor view they belong to, so replies find the right view.
Usage: python -m codeling.daemon ROOT [--port 8765] [--model http://localhost:8080]"""
import argparse
import ast
import asyncio
import json
import re
import shutil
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
from codeling import steps
from codeling.agent import ADVISE_SYSTEM, HIDDEN, LOCATE_SYSTEM, PLAN_SYSTEM, SPEC_SYSTEM, STRICT_HIDDEN, Model, ask, run_agent, to_openai
from codeling.index import Index
from codeling.locks import Lock, apply_lines, text_hash
from codeling.version import code_stamp

SCOPE = ("*.py", "*.md", "docs/*")  # files a user save or a proposal may touch (any project file can be opened and read)
HIDDEN_DIRS = {"__pycache__", "node_modules"}  # the file list skips these and every dot-folder


PLAN_DIR = ".codeling/plans"  # where Plan mode keeps its plans, relative to the project
MENTION = re.compile(r"(?<![\w@])@([\w][\w./-]*)")
MENTION_CHARS = 6000  # per mentioned file; a small model cannot take more
MEMO_CHARS = 1500  # how much of the session a prompt carries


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
        self.plan = ""  # the approved plan of the current agentic run
        self.notes: list[str] = []  # this session: one entry per question or proposal, oldest first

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
        if not rel or Path(rel).name.startswith("."):
            raise ValueError("a file name is required")
        p = self.safe(rel)
        if p.exists():
            raise ValueError(f"{rel} already exists")
        return rel, p

    def listing(self):
        """Every text file in the project: not the dot-folders (.git, .venv), caches, or files with a NUL byte (binary)."""
        def shown(p):
            parts = p.relative_to(self.root).parts
            if not p.is_file() or HIDDEN_DIRS & set(parts) or any(x.startswith(".") for x in parts):
                return False
            with p.open("rb") as f:
                return b"\0" not in f.read(1024)
        return sorted(str(p.relative_to(self.root)) for p in self.root.rglob("*") if shown(p))

    def readable(self, rel):
        p = (self.root / rel).resolve()
        if not p.is_relative_to(self.root):
            raise ValueError(f"not_allowed_path: {rel}")
        return p

    async def serve(self, ws):
        await ws.send(json.dumps({"type": "hello", "stamp": self.stamp, "root": str(self.root)}))
        self.notes.clear()  # a new connection is a new session
        params = StdioServerParameters(command=sys.executable, args=["-m", "codeling.mcp_server", str(self.root), str(self.audit)])
        async with stdio_client(params) as (r, w), ClientSession(r, w) as session:
            await session.initialize()
            mcp_tools = (await session.list_tools()).tools
            only = {"replace": {"edit_range"}, "insert": {"insert_after"}, "delete": {"delete_lines"}}  # what each edit mode lets the model use
            tools = {(m, e): to_openai(mcp_tools, STRICT_HIDDEN if m == "strict" else HIDDEN, names) for m in ("strict", "highlight") for e, names in only.items()}
            grep_tools = {"grep_file": to_openai(mcp_tools, HIDDEN | {"path", "cursor"}, {"grep", "read_range", "search_symbols"}), "grep_codebase": to_openai(mcp_tools, HIDDEN | {"cursor"}, {"grep", "read_range", "search_symbols"})}  # cursor hidden: small models pass line numbers as it  # read-only; the file scope pins path in code
            async def send(**m):
                try:
                    await ws.send(json.dumps(m))
                except websockets.ConnectionClosed:  # the client left while a reply was on its way: nothing to tell
                    pass

            try:
                async for raw in ws:
                    m = json.loads(raw)
                    if m["type"] == "prompt":
                        self.tasks[m["ref"]] = asyncio.create_task(self.prompt(m, session, tools, send, grep_tools))  # a task, so Stop can arrive meanwhile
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

    def mentions(self, prompt):
        """The text of every project file written as @path in the prompt, pasted as it is. Anything that is not a readable file inside the project (@dataclass) is left alone."""
        out = []
        for name in dict.fromkeys(MENTION.findall(prompt)):
            p = (self.root / name.rstrip(".")).resolve()
            if not p.is_relative_to(self.root) or not p.is_file() or {".git", ".venv"} & set(p.parts):
                continue
            try:
                text = p.read_text()
            except (UnicodeDecodeError, OSError):
                continue
            cut = "\n(cut here: the file is longer)" if len(text) > MENTION_CHARS else ""
            out.append(f"@{name} (the user mentioned this file; here is all of it):\n```\n{text[:MENTION_CHARS]}{cut}\n```\n\n")
        return "".join(out)

    def memo(self):
        """The session so far for the next prompt: the last few exchanges, trimmed to MEMO_CHARS from the end (a small model has little room)."""
        text = "\n\n".join(self.notes[-3:])[-MEMO_CHARS:]
        return f"Earlier in this session (the user's previous requests and your answers):\n{text}\n\n" if text else ""

    def context(self, m, lock, buffer):
        """What the model sees besides the selected lines: "index" (default, the project index), "file" (this file only) or "none"."""
        kind = m.get("context", "index")
        if kind == "index":
            with self.index_lock:
                self.index.update(self.root)  # incremental: only files whose content changed are parsed
                return self.index.context_for(m["path"], buffer, lock.start, lock.end, m["prompt"])
        return "" if kind == "none" else None  # None: the agent's own same-file block

    async def prompt(self, m, session, tools, send, grep_tools=None):
        ref = m["ref"]
        self.forces[ref] = force = asyncio.Event()

        async def emit(s, kind="event", **extra):
            await send(type=kind, ref=ref, text=s, **extra)

        model = self.model  # the planner, and the model for every prompt without an executor
        try:
            lock = Lock(m["start"], m["end"], m["mode"])
            buffer = m.get("text") or self.safe(m["path"]).read_text()  # the editor buffer, saved or not
            ctx = await asyncio.to_thread(self.context, m, lock, buffer)
            if m.get("edit") in ("ask", "grep_file", "grep_codebase"):  # a question: answer it, never propose an edit
                answer = await ask(self.model, session, m["prompt"], lock, m["path"], buffer, emit, think=m.get("think", False), force=force, ctx=ctx, memo=self.mentions(m["prompt"]) + self.memo(),
                                   tools=(grep_tools or {}).get(m["edit"]), scope=m["edit"].removeprefix("grep_"))
                self.notes.append(f"Question about {m['path']} lines {lock.start}-{lock.end}: {m['prompt']}\nYour answer: {answer[:600]}")
                return await send(type="answer", ref=ref, text=answer or "(the model gave no answer)")
            if m.get("edit") in ("plan_file", "plan_codebase"):  # the planner searches the open file or the codebase and writes a markdown plan; the TUI shows it and hands it to the executor
                plan = await ask(self.model, session, m["prompt"], lock, m["path"], buffer, emit, think=m.get("think", False), force=force, ctx=ctx, memo=self.mentions(m["prompt"]) + self.memo(),
                                 tools=(grep_tools or {}).get("grep_" + m["edit"].removeprefix("plan_")), scope=m["edit"].removeprefix("plan_"), write=PLAN_SYSTEM)
                if not plan.strip():
                    return await send(type="error", ref=ref, text="The planner wrote no plan. Press Up and Enter to retry.")
                plans = self.root / PLAN_DIR  # inside the project, so the planner's grep and the plan's Tweak can reach it; the .gitignore keeps plans out of commits
                plans.mkdir(parents=True, exist_ok=True)
                (plans.parent / ".gitignore").write_text("*\n")
                f = plans / f"plan-{len(list(plans.glob('plan-*.md'))) + 1}.md"
                f.write_text(plan)
                self.notes.append(f"Plan for {m['path']} lines {lock.start}-{lock.end}: {m['prompt']}\nYour plan:\n{plan[:600]}")
                return await send(type="plan", ref=ref, text=plan, file=str(f.relative_to(self.root)))
            if m.get("edit") == "locate":
                self.plan = m["prompt"]  # the executor reads it with each step: the plan holds details the step's one-line task leaves out
            if m.get("edit") == "locate":  # the approved plan becomes steps: where each edit goes, checked in code; the planner gets one retry with the problems
                def read(rel):
                    p = self.safe(rel)
                    return p.read_text() if p.is_file() else None
                feedback, found = "", None
                for attempt in range(2):
                    reply = await ask(self.model, session, m["prompt"], lock, m["path"], buffer, emit, think=m.get("think", False), force=force, ctx=ctx, memo=feedback,
                                      tools=(grep_tools or {}).get("grep_codebase"), scope="codebase", write=LOCATE_SYSTEM)
                    found = steps.parse(reply)
                    problems = [found] if isinstance(found, str) else steps.check(found, read, m["prompt"])
                    if not problems:
                        return await send(type="steps", ref=ref, steps=found)
                    await emit(f"the steps were refused: {'; '.join(problems)}")
                    feedback = f"Your last reply was refused:\n{reply[:1500]}\nProblems: " + "; ".join(problems) + "\nWrite the corrected steps.\n\n"
                return await send(type="error", ref=ref, text="The planner could not write usable steps: " + "; ".join(problems))
            model = self.executor(m)
            fmt = m.get("format", "tool")  # "block": the model replies with a code block and Codeling makes the edit_range call (replace and insert modes)
            kind = "replace" if fmt == "block" and m.get("edit", "replace") in ("replace", "insert") else m.get("edit", "replace")
            tests = m.get("tests") or " ".join(re.findall(r"\btest_\w+", m["prompt"]))  # a planner that names the tests in the task text but not in its field
            if not tests and m.get("executor") and (d := re.match(r"\s*(?:async\s+)?def\s+(\w+)", (buffer.splitlines() or [""])[max(lock.start - 1, 0)] if buffer.strip() else "")):
                tests = f"test_{d.group(1)}"  # an agentic step on a function: its usual test_<function> tests
            async def verify(p):  # the step names tests: run them on a scratch copy of the project with the edit applied
                bad = await self.run_tests(m["path"], apply_lines(buffer, p["start"], p["end"], p["new_text"]), " or ".join(re.split(r"[,\s]+", tests.strip())))
                if bad and model is not self.model:  # the bigger planner reads the failure and tells the smaller executor what is wrong
                    advice = (await self.model.chat([{"role": "system", "content": ADVISE_SYSTEM}, {"role": "user", "content": f"Tests:\n```python\n{src}\n```\nTheir code:\n```python\n{p['new_text']}\n```\nFailure:\n{bad}"}], [], think=0)).get("content") or ""
                    await emit(f"advice from the planner:\n{advice}")
                    bad += f"\nThe planner says:\n{advice}"
                return bad
            src = self.tests_source(tests)
            if src and model is not self.model:  # the planner writes the algorithm for the smaller executor, from the function and the tests
                code = buffer.splitlines()[lock.start - 1] if buffer.strip() else ""  # the signature only
                spec = (await self.model.chat([{"role": "system", "content": SPEC_SYSTEM}, {"role": "user", "content": f"Signature ({m['path']}):\n```\n{code}\n```\nTests:\n```python\n{src}\n```\nTask: {m['prompt']}" + (f"\nThe approved plan (use its algorithm if it passes the tests):\n{self.plan[:3000]}" if self.plan else "")}], [], think=0)).get("content") or ""
                await emit(f"algorithm from the planner:\n{spec}")
                m = m | {"prompt": f"{m['prompt']}\nFollow this algorithm:\n{spec}"} if spec.strip() else m
            p = await run_agent(model, session, tools[m["mode"], kind], m["prompt"], lock, m["path"], buffer, emit,
                                think=m.get("think", False), edit=m.get("edit", "replace"), force=force, fail_limit=m.get("attempts", 2), ctx=ctx, fmt=fmt, memo=self.mentions(m["prompt"]) + self.memo() + (f"The approved plan, of which this task is one step (the details of this step are in it):\n{self.plan[:3000]}\n\n" if self.plan and m.get("use_plan") else "") + (f"These tests must pass after your edit:\n```python\n{src}\n```\n\n" if src else ""), verify=verify if tests else None)
            if p:
                self.notes.append(f"Task for {m['path']} lines {lock.start}-{lock.end}: {m['prompt']}\nYou proposed:\n{p['new_text'][:600]}")
            await (send(type="proposal", ref=ref, **p) if p else send(type="no_proposal", ref=ref))
        except asyncio.CancelledError:
            await send(type="cancelled", ref=ref)
        except httpx.ConnectError:
            await send(type="error", ref=ref, text=f"Can't reach the model at {getattr(model, 'url', '?')}. Start llama-server, then press Up and Enter to retry.")
        except Exception as e:
            await send(type="error", ref=ref, text=f"{type(e).__name__}: {e}")
        finally:
            self.tasks.pop(ref, None)
            self.forces.pop(ref, None)

    def tests_source(self, names):
        """The source of the tests a step names (by name or name prefix) plus the short helpers of their file, for the executor to read. "" when none are found."""
        want, out = [n for n in re.split(r"[,\s]+", names.strip()) if n], []
        for f in sorted(self.root.glob("**/test_*.py")):
            if {".git", ".venv", ".codeling"} & set(f.relative_to(self.root).parts):
                continue
            try:
                text = f.read_text()
                top = [n for n in ast.parse(text).body if isinstance(n, ast.FunctionDef)]
            except (SyntaxError, UnicodeDecodeError, OSError):
                continue
            keep = [n for n in top if n.name.startswith("test_") and any(n.name.startswith(w) for w in want)]
            if keep:  # shortcut: helpers are only the short top-level functions that are not tests
                out += [ast.get_source_segment(text, n) for n in top if not n.name.startswith("test_") and n.end_lineno - n.lineno < 8] + [ast.get_source_segment(text, n) for n in keep]
        return "\n\n".join(out)[:3000]

    async def run_tests(self, rel, text, expr):
        """None when the tests named by `expr` (a pytest -k expression) pass with `rel` holding `text`, else the end of pytest's output. Runs in a copy: the project is untouched."""
        with tempfile.TemporaryDirectory() as tmp:
            shutil.copytree(self.root, tmp, dirs_exist_ok=True, ignore=shutil.ignore_patterns(".git", ".codeling", "__pycache__", ".venv", "node_modules"))  # shortcut: copies the whole project, fine for small ones
            (Path(tmp) / rel).write_text(text)
            proc = await asyncio.create_subprocess_exec(sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "-W", "ignore", "--tb=short", "-k", expr, cwd=tmp,
                                                        stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
            try:
                out = (await asyncio.wait_for(proc.communicate(), 120))[0].decode(errors="replace")
            except asyncio.TimeoutError:
                proc.kill()
                return "the tests took more than 120 seconds"
        return None if proc.returncode in (0, 5) else out[-1500:]  # 5: no test matched, so nothing to check

    def executor(self, m):
        """The model for an edit: the one in use, unless a plan picked an executor ("local", or a cloud model id that comes with the key)."""
        e = m.get("executor")
        return self.model if not e else self.local if e == "local" else CloudModel(m["key"], e)

    async def handle(self, m, send):
        t, ref = m["type"], m.get("ref")
        if t == "files.get":
            await send(type="files", files=self.listing())
        elif t == "session.clear":
            self.notes.clear()
            self.plan = ""
            await send(type="event", ref=ref, text="new session")
        elif t == "shell":  # the user typed !command: run it in the project; its tail goes to the user and, as a note, to the model's next prompt
            try:
                proc = await asyncio.create_subprocess_shell(m["cmd"], cwd=self.root, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
                raw = (await asyncio.wait_for(proc.communicate(), 120))[0]
                code = proc.returncode
            except asyncio.TimeoutError:
                proc.kill()
                raw, code = b"(stopped after 120 seconds)", -1
            out = raw.decode(errors="replace")[-3000:]  # the end is where test summaries are
            self.notes.append(f"The user ran `{m['cmd']}` in the project (exit {code}). Output:\n{out[-MEMO_CHARS // 2:]}")
            await send(type="shell", ref=ref, cmd=m["cmd"], code=code, text=out)
        elif t == "model.use":  # the TUI picked a cloud model (with its key, kept only in memory here) or went back to the local one
            self.model = CloudModel(m["key"], m["cloud"]) if m.get("cloud") else self.local
            await send(type="event", ref=ref, text=f"model: {m['cloud'] or 'local'}")
        elif t == "plan.save":  # the plan as approved (tweaks included), written back to its file; nothing else under .codeling can be written
            rel = m["path"]
            if Path(rel).parent.as_posix() != PLAN_DIR:
                raise ValueError(f"not_allowed_path: {rel}")
            self.safe(rel).write_text(m["text"])
            self.plan = m["text"]  # the approved plan: steps run with `use_plan` carry it to the executor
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
            text = self.readable(m["path"]).read_text()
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
                path.endswith(".py") and compile(text, path, "exec")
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
    async with websockets.serve(d.serve, "localhost", a.port, origins=[None]):  # only programs, not web pages, may connect: the daemon can now run shell commands
        print(f"codeling daemon on ws://localhost:{a.port}, root {d.root}", flush=True)
        await asyncio.Future()


if __name__ == "__main__":
    asyncio.run(main())
