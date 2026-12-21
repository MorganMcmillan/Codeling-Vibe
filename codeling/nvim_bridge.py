"""Relay between Neovim and the daemon: JSON lines on stdin/stdout, a websocket to the daemon.
Neovim has no websocket client, so this process also does the few jobs the TUI does on its own side:
starting the daemon and model server (unless --connect), filling in settings.json values, and finding anchors (`span`).
Usage: python -m codeling.nvim_bridge ROOT [--port 8765] [--connect] [--settings FILE]"""
import argparse
import asyncio
import json
import os
import signal
import sys
from pathlib import Path

from websockets import connect

from codeling import steps
from codeling.cloud import CLOUD_MODELS, check_key, load_key
from codeling.launch import Launcher, models
from codeling.locks import text_hash
from codeling.version import code_stamp

DEFAULTS = {"think": 0, "attempts": 2, "model": None, "format": "block", "executor": "local"}  # as CodelingApp.settings
CLOUD_IDS = [m["id"] for m in CLOUD_MODELS]


def out(**m):
    print(json.dumps(m), flush=True)


def load_settings(path):
    s = dict(DEFAULTS)
    try:
        s |= json.loads(Path(path).read_text())
    except (OSError, ValueError):
        pass  # first run, or a damaged file: the defaults
    if s["executor"] != "local" and s["executor"] not in CLOUD_IDS:
        s["executor"] = "local"
    return s


async def run(a):
    root = Path(a.root).resolve()
    launcher = None if a.connect else Launcher(root, daemon_port=a.port)
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    loop.add_signal_handler(signal.SIGTERM, stop.set)
    s = load_settings(a.settings)
    if launcher:
        launcher.model = s["model"]
        for msg, _ in await launcher.start():
            out(type="event", text=msg)
        if "model" in launcher.procs:
            async def ready():
                why = await launcher.model_ready()
                out(type="event", text="model server ready" if why is None else why)
            asyncio.create_task(ready())
    for _ in range(100):  # the daemon may still be starting
        try:
            ws = await connect(f"ws://localhost:{a.port}")
            break
        except OSError:
            await asyncio.sleep(0.2)
    else:
        return out(type="error", text=f"can't reach the daemon on port {a.port}")
    if s["model"] in CLOUD_IDS:  # the daemon starts on the local model
        await ws.send(json.dumps({"type": "model.use", "cloud": s["model"], "key": load_key()}))

    async def set_model(model_id):
        """What CodelingApp.apply_model does: remember the choice, fit the thinking budget, restart the model server we started."""
        entry = next((e for e in models() if e["id"] == model_id), None)
        if entry is None:
            return out(type="error", text=f"unknown model {model_id}")
        key = load_key() if entry.get("cloud") else None
        if entry.get("cloud") and (not key or await check_key(key) == "invalid"):
            return out(type="error", text="no working Anthropic API key: put it in ~/.config/codeling/anthropic_key (or ANTHROPIC_API_KEY)")
        await ws.send(json.dumps({"type": "model.use", "cloud": model_id if entry.get("cloud") else None, "key": key}))
        cur = load_settings(a.settings)
        cur["model"] = model_id
        cur["think"] = (cur["think"] or 1024) if entry["thinks"] else 0
        Path(a.settings).write_text(json.dumps(cur, indent=2))
        out(type="event", text=f"model: {entry['label']}")
        if launcher:
            for msg, _ in await launcher.switch_model(model_id):
                out(type="event", text=msg)
            if "model" in launcher.procs:
                why = await launcher.model_ready()
                out(type="event", text="model server ready" if why is None else why)
        elif not entry.get("cloud"):
            out(type="event", text="connect mode: restart your own model server with this model")

    async def from_daemon():
        async for raw in ws:
            m = json.loads(raw)
            if m["type"] == "hello":
                if Path(m["root"]).resolve() != root:
                    out(type="error", text=f"This daemon serves {m['root']}, not {root}. Edits would go to the wrong folder: stop it and restart.")
                if m["stamp"] != code_stamp():
                    out(type="error", text="The daemon is running older code than what is on disk. Restart it, or new features will silently not work.")
            else:
                print(raw, flush=True)
        stop.set()

    async def from_nvim():
        while line := await asyncio.to_thread(sys.stdin.readline):
            m = json.loads(line)
            s = load_settings(a.settings)
            if m["type"] == "span":  # answered here, never sent on
                out(type="span", ref=m["ref"], result=steps.span(m["text"], m["path"], m.get("symbol"), m.get("line")))
                continue
            if m["type"] == "models.get":
                out(type="models", models=[{"id": e["id"], "label": e["label"]} for e in models()], current=s["model"])
                continue
            if m["type"] == "model.set":  # a restart can take long: do not hold up the other messages
                asyncio.create_task(set_model(m["id"]))
                continue
            if m["type"] == "prompt":
                m |= dict(think=s["think"], attempts=s["attempts"], format=s["format"])
                if m.pop("step", False):  # a step of a plan run: the chosen executor does it
                    m["executor"] = s["executor"]
                    if s["executor"] != "local":
                        m["key"] = load_key()
                    elif launcher:
                        for msg, _ in await launcher.ensure_local():
                            out(type="event", text=msg)
            elif m["type"] == "file.save" and "disk_hash" not in m:
                try:
                    m["disk_hash"] = text_hash((root / m["path"]).read_text())
                except OSError:
                    pass  # the daemon reports the missing file
            await ws.send(json.dumps(m))
        stop.set()  # stdin closed: Neovim is gone

    tasks = [asyncio.create_task(from_daemon()), asyncio.create_task(from_nvim())]
    try:
        await stop.wait()
    finally:
        for t in tasks:
            t.cancel()
        await ws.close()
        if launcher:
            launcher.stop()  # only what it started


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("root")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--connect", action="store_true", help="only connect: the daemon and model are already running")
    ap.add_argument("--settings", default=str(Path(__file__).resolve().parent.parent / "settings.json"))
    asyncio.run(run(ap.parse_args()))
    os._exit(0)  # a thread may still sit in stdin.readline; it would hold the exit


if __name__ == "__main__":
    main()
