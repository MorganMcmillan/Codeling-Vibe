"""Has the model add a "How it works" section (with code from boids.py) to a README, and checks each reply and proposal is a valid fenced block.
Usage: [THINK=1024] [REPS=3] PYTHONPATH=. uv run python scripts/readme_check.py WORKDIR [MODEL_URL]
WORKDIR gets a copy of README.md and boids.py from the boids project; nothing in the original is touched."""
import asyncio, json, os, re, shutil, sys, websockets
from codeling.agent import Model, fenced_text
from codeling.daemon import Daemon

SRC = "/home/morgan/projects/Vibe Coded Projects/Claude's Random Projects/boids"
THINK, REPS = int(os.environ.get("THINK", "1024")), int(os.environ.get("REPS", "3"))
PROMPT = "Add a 'How it works' section at the end, explaining the three rules, with a short code example copied from @boids.py in a python code block."


def balanced(text):  # every ``` fence opened is closed
    return len(re.findall(r"^\s*```", text, re.M)) % 2 == 0


async def main(work, url):
    shutil.rmtree(work, ignore_errors=True)
    os.makedirs(work)
    for f in ("README.md", "boids.py"):
        shutil.copy(f"{SRC}/{f}", work)
    d = Daemon(work, Model(url))
    rows = []
    async with websockets.serve(d.serve, "localhost", 8799), websockets.connect("ws://localhost:8799") as ws:
        for i in range(REPS):
            readme = (d.root / "README.md").read_text()
            n = len(readme.splitlines())
            await ws.send(json.dumps(dict(type="prompt", ref=f"r{i}", path="README.md", start=1, end=n, mode="strict", edit="replace", think=THINK, format="block", prompt=PROMPT)))
            raw, outcome = "", None
            while True:
                m = json.loads(await asyncio.wait_for(ws.recv(), 900))
                if m.get("ref") != f"r{i}":
                    continue
                if m["type"] == "event":
                    print("  event:", m["text"][:300].replace("\n", " "), flush=True)
                if m["type"] == "stream" and m.get("sub") == "content":
                    raw += m["text"]
                elif m["type"] in ("proposal", "no_proposal", "error"):
                    outcome = m
                    break
            new = outcome.get("new_text", "") if outcome["type"] == "proposal" else ""
            row = dict(rep=i, outcome=outcome["type"], reply_has_block=fenced_text(raw) is not None, reply_balanced=balanced(raw),
                       new_text_balanced=balanced(new), has_section="how it works" in new.lower(), keeps_intro="Flocking simulation" in new, chars=len(new))
            rows.append(row)
            print(json.dumps(row), flush=True)
            (d.root / f"proposal_{i}.md").write_text(new)
            (d.root / f"reply_{i}.txt").write_text(raw)
    ok = all(r["outcome"] == "proposal" and r["new_text_balanced"] and r["has_section"] and r["keeps_intro"] for r in rows)
    print("ALL OK" if ok else "PROBLEMS", flush=True)


asyncio.run(main(sys.argv[1], sys.argv[2] if len(sys.argv) > 2 else "http://localhost:8081"))
