"""Goal run: migrate sample_project/contacts.py from a JSON file to SQLite, one locked region at a time, thinking budget from THINK.
Usage: [THINK=0] PYTHONPATH=. uv run python scripts/sqlite_migrate.py WORKDIR [MODEL_URL]
Prints each step's events, then runs the migrated module for real and checks it."""
import ast, asyncio, json, os, shutil, subprocess, sys, tempfile, websockets
from codeling.agent import Model
from codeling.daemon import Daemon
from codeling.locks import apply_lines, text_hash

THINK = int(os.environ.get("THINK", "0"))  # thinking budget in tokens; 0 (default) for a model without a thinking mode, such as Qwen

STEPS = [  # (what to lock, prompt) -- written the way a person would, not tuned for the model
    ("header", "Switch this from JSON to SQLite: import sqlite3 instead of json, and make DB the filename contacts.db."),
    ("load_contacts", "Migrate this function to SQLite. Create the contacts table (name, phone, email) if it does not exist, then return all rows as a list of dicts."),
    ("save_contact", "Migrate this function to SQLite. Update the contact with this name if it exists, otherwise insert a new one."),
    ("find_contact", "Migrate this function to SQLite. Look the contact up by name, ignoring case, and return a dict or None."),
    ("delete_contact", "Migrate this function to SQLite. Delete the contact with this name."),
]


def region(src, what):
    tree = ast.parse(src)
    if what == "header":
        first = next(n for n in tree.body if isinstance(n, ast.FunctionDef))
        return 1, first.lineno - 3  # imports and DB, not the blank lines before the first def
    n = next(x for x in tree.body if isinstance(x, ast.FunctionDef) and x.name == what)
    return n.lineno, n.end_lineno


async def main(work, url):
    shutil.rmtree(work, ignore_errors=True)
    shutil.copytree("sample_project", work)
    d = Daemon(work, Model(url))
    results = {}
    async with websockets.serve(d.serve, "localhost", 8798), websockets.connect("ws://localhost:8798") as ws:
        for what, prompt in STEPS:
            cur = (d.root / "contacts.py").read_text()
            start, end = region(cur, what)
            print(f"\n=== {what} lines {start}-{end}: {prompt}")
            await ws.send(json.dumps(dict(type="prompt", ref="r", path="contacts.py", start=start, end=end, mode="strict", edit="replace", think=THINK, prompt=prompt)))
            think_chars = 0
            while True:
                m = json.loads(await asyncio.wait_for(ws.recv(), 900))
                if m["type"] == "stream" and m["sub"] == "thinking": think_chars += len(m["text"])
                if m["type"] == "event": print("  ", m["text"][:240])
                if m["type"] == "proposal":
                    print(m["diff"], "\n   flagged:", m.get("flagged"), "malformed:", m.get("malformed"))
                    cur = (d.root / "contacts.py").read_text()
                    await ws.send(json.dumps(dict(type="file.save", ref="r", path="contacts.py", text=apply_lines(cur, m["start"], m["end"], m["new_text"]),
                                                  disk_hash=text_hash(cur), source="proposal", summary=m["summary"])))
                if m["type"] in ("saved", "no_proposal", "error"):
                    results[what] = m["type"]; print(f"  -> {m['type']} (thinking streamed: {think_chars} chars)", m.get("text", "")[:200]); break
    src = (d.root / "contacts.py").read_text()
    print("\n===== FINAL FILE =====\n" + src)
    print("steps:", results)
    ok = all(v == "saved" for v in results.values()) and len(results) == len(STEPS)
    probe = (  # run it for real in a clean dir
        "import contacts as c\n"
        "assert c.load_contacts() == [], c.load_contacts()\n"
        "c.save_contact('Ann', '1'); c.save_contact('Bob', '2', 'b@x')\n"
        "c.save_contact('Ann', '9', 'a@x')\n"
        "assert sorted(x['name'] for x in c.load_contacts()) == ['Ann', 'Bob'], c.load_contacts()\n"
        "assert c.find_contact('ann')['phone'] == '9', c.find_contact('ann')\n"
        "assert c.find_contact('zed') is None\n"
        "c.delete_contact('Bob')\n"
        "assert [x['name'] for x in c.load_contacts()] == ['Ann'], c.load_contacts()\n"
        "print('BEHAVIOUR OK')\n")
    with tempfile.TemporaryDirectory() as t:
        shutil.copy(d.root / "contacts.py", t)
        r = subprocess.run([sys.executable, "-c", probe], cwd=t, capture_output=True, text=True, timeout=60)
    print(r.stdout.strip() or r.stderr.strip()[-600:])
    ok = ok and "BEHAVIOUR OK" in r.stdout and "json" not in src
    print("RESULT", "PASS" if ok else "FAIL"); sys.exit(0 if ok else 1)

asyncio.run(main(sys.argv[1], sys.argv[2] if len(sys.argv) > 2 else "http://localhost:8081"))
