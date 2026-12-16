"""Goal run: lock one function at a time, ask the model for a debug print, auto-approve, verify.
Usage: PYTHONPATH=. uv run python scripts/debug_prints.py WORKDIR"""
import ast, asyncio, json, shutil, sys, websockets
from codeling.agent import Model
from codeling.daemon import Daemon
from codeling.locks import apply_lines, text_hash

PROMPT = "Insert print('DEBUG {name}') as the first statement inside the function {name}."


async def main(work):
    shutil.rmtree(work, ignore_errors=True)
    shutil.copytree("sample_project", work)
    d = Daemon(work, Model())
    async with websockets.serve(d.serve, "localhost", 8799), websockets.connect("ws://localhost:8799") as ws:
        for fn in ["load_contacts", "save_contact", "find_contact", "delete_contact"]:  # re-parsed each time: line numbers drift
            tree = ast.parse((d.root / "contacts.py").read_text())
            n = next(x for x in tree.body if isinstance(x, ast.FunctionDef) and x.name == fn)
            await ws.send(json.dumps(dict(type="prompt", ref="r", path="contacts.py", start=n.lineno, end=n.end_lineno, mode="strict", edit="insert", prompt=PROMPT.format(name=fn))))
            while True:
                m = json.loads(await asyncio.wait_for(ws.recv(), 600))
                if m["type"] == "event": print("  ", m["text"][:200])
                if m["type"] == "proposal":
                    print(m["diff"])
                    cur = (d.root / "contacts.py").read_text()  # approve = save the proposed text (the TUI does the same)
                    await ws.send(json.dumps(dict(type="file.save", ref="r", path="contacts.py", text=apply_lines(cur, m["start"], m["end"], m["new_text"]),
                                                  disk_hash=text_hash(cur), source="proposal", summary=m["summary"])))
                if m["type"] in ("saved", "no_proposal", "error"):
                    print(fn, "->", m["type"]); break
    src = (d.root / "contacts.py").read_text()
    orig = open("sample_project/contacts.py").read()
    fns = ["load_contacts", "save_contact", "find_contact", "delete_contact"]
    tree = ast.parse(src)
    inside = {n.name: any(f"DEBUG {n.name}" in ast.unparse(s) and isinstance(s, ast.Expr) for s in n.body[:1]) for n in tree.body if isinstance(n, ast.FunctionDef)}
    stripped = "".join(l for l in src.splitlines(True) if not l.strip().startswith("print('DEBUG"))
    ok = all(inside.get(f) for f in fns) and stripped == orig  # print is the first statement inside each function AND nothing else changed
    print(src); print("RESULT", "PASS" if ok else "FAIL")
    sys.exit(0 if ok else 1)

asyncio.run(main(sys.argv[1]))
