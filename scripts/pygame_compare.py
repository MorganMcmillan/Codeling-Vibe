"""Same task, same model, same limits, two ways: through Codeling (insert_after tool call into an empty file) and as a plain chat (code block).
usage: python scripts/pygame_compare.py OUTDIR URL REPS"""
import asyncio, json, os, re, subprocess, sys, time, websockets
from pathlib import Path
from codeling.agent import Model, fenced_code
from codeling.daemon import Daemon
from codeling.locks import apply_lines, text_hash

TASK = "Create a simple top-down 2D racing game in Pygame."
THINK = 1024
CAP = 4096
TALK = re.compile(r"\b(tool|tool call|insert_after|after_text|new_text|arguments|json|call the|function call)\b", re.I)
PLAIN_NOTE = (" First think briefly: a few sentences on what the code must do, and no more than that. "
              "Never write out the full code while thinking; when you know what to do, write it.")


class Rec(Model):
    def __init__(self, *a, **k):
        super().__init__(*a, **k)
        self.max_tokens, self.thoughts = CAP, []

    async def chat(self, messages, tools, think=False, on_delta=None):
        msg = await super().chat(messages, tools, think=think, on_delta=on_delta)
        self.thoughts.append(msg.get("reasoning_content") or "")
        return msg


async def codeling(work: Path, url, fmt="tool"):
    work.mkdir(parents=True, exist_ok=True)
    (work / "racing.py").write_text("")
    m = Rec(url)
    d = Daemon(work, m)
    events = []
    async with websockets.serve(d.serve, "localhost", 0) as srv, websockets.connect(f"ws://localhost:{srv.sockets[0].getsockname()[1]}") as ws:
        await ws.send(json.dumps(dict(type="prompt", ref="r", path="racing.py", start=1, end=1, mode="strict", edit="insert", format=fmt, think=THINK, attempts=2, context="none", prompt=TASK)))
        while True:
            r = json.loads(await asyncio.wait_for(ws.recv(), 1800))
            if r["type"] == "event":
                events.append(r["text"][:200])
            if r["type"] == "proposal":
                if not r.get("malformed"):
                    await ws.send(json.dumps(dict(type="file.save", ref="r", path="racing.py", text=apply_lines("", r["start"], r["end"], r["new_text"]), disk_hash=text_hash(""), source="proposal", summary=r["summary"])))
                else:
                    (work / "racing.py").write_text(r["new_text"])
                    events.append("malformed draft kept")
            if r["type"] in ("saved", "no_proposal", "error"):
                return r["type"], events, m.thoughts


async def plain(work: Path, url):
    work.mkdir(parents=True, exist_ok=True)
    m = Rec(url)
    system = "You write Python code. Reply with one complete Python file in a ```python block." + PLAIN_NOTE
    messages = [{"role": "system", "content": system}, {"role": "user", "content": TASK}]
    msg = await m.chat(messages, [], think=THINK)
    events = []
    if not (msg.get("content") or "").strip() and msg.get("_finish") in ("thinking_limit", "length"):
        events.append("(thinking cut short; handing the model its notes and asking for the code)")
        notes = (msg.get("reasoning_content") or "(none)")[-4000:]
        msg = await m.chat(messages + [{"role": "user", "content": f"Your notes so far:\n{notes}\n\nThat is enough thinking. Write the code now."}], [], think=False)
    code = fenced_code(msg.get("content"))
    if code:
        (work / "racing.py").write_text(code)
    return ("saved" if code else "no_code"), events, m.thoughts


def probe(work: Path):
    f = work / "racing.py"
    if not f.exists() or not f.read_text().strip():
        return {"status": "no_file"}
    try:
        compile(f.read_text(), str(f), "exec")
    except SyntaxError as e:
        return {"status": "syntax_error", "error": f"line {e.lineno}: {e.msg}"}
    subprocess.run(["uv", "run", "--with", "pygame-ce", "python", str(Path(__file__).parent / "pygame_probe.py"), str(f), str(work / "probe")], timeout=60, capture_output=True)
    try:
        return json.loads((work / "probe.json").read_text())
    except OSError:
        return {"status": "probe_failed"}


async def main(out: Path, url, reps):
    out.mkdir(parents=True, exist_ok=True)
    rows = []
    for i in range(1, reps + 1):
        arms = {"codeling": codeling, "block": lambda w, u: codeling(w, u, "block"), "plain": plain}
        for arm in os.environ.get("ARMS", "codeling,plain").split(","):  # e.g. ARMS=block to add one arm to an earlier run
            fn = arms[arm]
            work, t0 = out / f"{arm}_{i}", time.time()
            try:
                status, events, thoughts = await fn(work, url)
            except Exception as e:
                status, events, thoughts = f"error: {e!r}"[:120], [], []
            text = " ".join(thoughts)
            code = (work / "racing.py").read_text() if (work / "racing.py").exists() else ""
            row = dict(arm=arm, rep=i, status=status, seconds=round(time.time() - t0), thinking_chars=len(text), tool_talk=len(TALK.findall(text)), model_calls=len(thoughts),
                       lines=len(code.splitlines()), events=events, **{"probe": probe(work)})
            rows.append(row)
            (work / "thinking.txt").write_text("\n\n=====\n\n".join(thoughts))
            print(json.dumps(row), flush=True)
            (out / "results.jsonl").open("a").write(json.dumps(row) + "\n")


if __name__ == "__main__":
    asyncio.run(main(Path(sys.argv[1]), sys.argv[2], int(sys.argv[3])))
