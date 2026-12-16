"""Replay one prompt against a locked range through the daemon and print every event. Usage: repro.py WORKDIR START END 'prompt'"""
import asyncio, json, shutil, sys, traceback, websockets
from codeling.agent import Model
from codeling.daemon import Daemon

async def main(work, start, end, text, think="", edit="replace"):
    shutil.rmtree(work, ignore_errors=True)
    shutil.copytree("sample_project", work)
    d = Daemon(work, Model())
    async with websockets.serve(d.serve, "localhost", 8798), websockets.connect("ws://localhost:8798") as ws:
        await ws.send(json.dumps(dict(type="prompt", ref="r", path="contacts.py", start=int(start), end=int(end), mode="strict", prompt=text, think=bool(think), edit=edit)))
        streamed = ""
        while True:
            m = json.loads(await asyncio.wait_for(ws.recv(), 600))
            if m["type"] == "stream":
                streamed += m["text"]
                continue
            print(m["type"], (m.get("text") or m.get("diff") or "")[:1500])
            if m["type"] in ("proposal", "no_proposal", "error"):
                print("STREAMED:", repr(streamed[:700])); break
asyncio.run(main(*sys.argv[1:7]))
