"""Supervised agent-mode run on a project: Qwen plans and locates, SmolLM3 executes, a person (or Claude) approves each step by file.
usage: python scripts/rpg_agent.py PROJECT OUTDIR "request"
Starts its own two llama-servers (ports 8191 planner, 8192 executor) and the real TUI headless (Textual pilot). Stops them at the end.
Supervision: when a plan or step proposal is up, OUTDIR/pending.json describes it; write approve | deny | stop | quit into OUTDIR/decision.
OUTDIR/log.txt follows the app's log; OUTDIR/done appears when the run ends."""
import asyncio, glob, json, os, subprocess, sys
from pathlib import Path

import httpx
import websockets
from textual.widgets import Static

from codeling.agent import Model
from codeling.app import CodelingApp, PlanScreen
from codeling.daemon import Daemon

root, out, request = Path(sys.argv[1]).resolve(), Path(sys.argv[2]).resolve(), sys.argv[3]
out.mkdir(parents=True, exist_ok=True)
hub = Path.home() / ".cache/huggingface/hub"
QWEN = sorted(glob.glob(str(hub / "models--Qwen--Qwen2.5-Coder-7B-Instruct-GGUF/snapshots/*/*q4_k_m-00001-of-00002.gguf")))[0]
SMOL = sorted(glob.glob(str(hub / "models--ggml-org--SmolLM3-3B-GGUF/snapshots/*/SmolLM3-Q4_K_M.gguf")))[0]
HERE = Path(__file__).resolve().parent.parent
procs = []


def free_port():
    import socket
    with socket.socket() as k:
        k.bind(("localhost", 0))
        return k.getsockname()[1]


PLAN_PORT, EXEC_PORT = free_port(), free_port()


def serve(model, port, extra=()):
    log = open(out / f"llama_{port}.log", "w")
    p = subprocess.Popen(["nice", "-n", "10", str(Path.home() / "bin/llama/llama-server"), "-m", model, "--jinja", *extra, "-c", "12288", "-np", "1", "-t", "4", "--port", str(port)], stdout=log, stderr=log)
    procs.append(p)


async def healthy(port):
    async with httpx.AsyncClient() as c:
        while True:
            try:
                if (await c.get(f"http://localhost:{port}/health")).status_code == 200:
                    return
            except httpx.HTTPError:
                pass
            await asyncio.sleep(3)


def note(s):
    with open(out / "log.txt", "a") as f:
        f.write(s + "\n")


async def supervise(app, pilot):
    shown = None
    seen = 0
    while True:
        await pilot.pause(0.5)
        log = [str(w.render()) for w in app.main.query("#log Static")]
        for line in log[seen:]:
            note(line)
        seen = len(log)
        s = app.screen if isinstance(app.screen, PlanScreen) else app.main.suggestion
        if s and s is not shown:
            shown = s
            if isinstance(s, PlanScreen):
                kind, label, info = "plan", None, {"path": s.path, "summary": s.summary, "proposed": s.text}
            else:
                kind, label = "step", s.label
                info = {"path": s.path, "edit": app.main.edit, "summary": s.p.get("summary"), "proposed": s.p["new_text"],
                        "range": [s.p["start"], s.p["end"]], "before": app.main.ed.text(), "after": s.after}
            (out / "decision").unlink(missing_ok=True)
            (out / "pending.json").write_text(json.dumps({"kind": kind, "label": label, **info}, indent=1, default=str))
            note(f"== waiting on {kind} {label or ''}")
        if shown is not None and s is shown and (out / "decision").exists():
            d = (out / "decision").read_text().strip()
            (out / "decision").unlink()
            (out / "pending.json").unlink(missing_ok=True)
            note(f"== decision: {d}")
            if d == "quit":
                return
            await pilot.press({"approve": "enter", "deny": "escape", "stop": "s"}[d])
        if shown is not None and shown is not app.screen and shown is not app.main.suggestion:
            shown = None
        if app.main.job is None and seen and any(l.startswith("run ") for l in log):
            return


async def main():
    serve(QWEN, PLAN_PORT)
    serve(SMOL, EXEC_PORT, ["--chat-template-file", str(HERE / "codeling/smollm3-tools.jinja")])
    await asyncio.gather(healthy(PLAN_PORT), healthy(EXEC_PORT))
    note("both models up")
    d = Daemon(root, Model(f"http://localhost:{PLAN_PORT}"))
    d.local = Model(f"http://localhost:{EXEC_PORT}")  # "local" executor = SmolLM3; the planner stays Qwen
    settings = out / "settings.json"
    settings.write_text(json.dumps({"think": 1024, "attempts": 3, "model": None, "format": "block", "executor": "local"}))
    async with websockets.serve(d.serve, "localhost", 0) as srv:
        app = CodelingApp(f"ws://localhost:{srv.sockets[0].getsockname()[1]}", settings_path=settings)
        async with app.run_test(size=(140, 50)) as pilot:
            await pilot.pause(1)
            await app.send(type="file.get", path=sys.argv[4] if len(sys.argv) > 4 else "rpg/combat.py")
            for _ in range(100):
                if app.main.path:
                    break
                await pilot.pause(0.1)
            app.main.query_one("#editmode").value = "plan_codebase"
            await pilot.pause()
            app.main.query_one("#code").focus()
            await pilot.press("enter")
            app.main.query_one("#prompt").value = request
            await pilot.press("enter")
            await supervise(app, pilot)


try:
    asyncio.run(main())
finally:
    for p in procs:
        p.terminate()
        p.wait()  # the ports must be free before the next run
    (out / "done").write_text("done")
