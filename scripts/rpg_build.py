"""Stated goal: SmolLM3 writes the Crypt game from an empty project, one function at a time, with the index as its context.
Usage: [THINK=512] PYTHONPATH=. uv run python scripts/rpg_build.py WORKDIR [MODEL_URL]
I act as architect: each step names a module and describes one definition; the model writes it into a one-line placeholder through a real daemon
(the index sees every saved step). Afterwards the hidden Crypt tests run against whatever got built."""
import ast, asyncio, json, os, re, shutil, subprocess, sys, time, websockets
from pathlib import Path
from codeling.agent import Model
from codeling.daemon import Daemon
from codeling.locks import apply_lines, text_hash, undefined_in_functions
from codeling.index import Index, bad_call, import_name_problem
import scripts.rpg_trials as T

REF = T.HERE / "reference"
SPEC = {s[2].split(".")[-1]: s[4] for s in T.STEPS}  # the function requests from the experiment
PLACE = "# TODO"


def sig(rel, name):
    text = (REF / rel).read_text()
    node = T.find(ast.parse(text), name)
    return "\n".join(text.splitlines()[node.lineno - 1 : node.body[0].lineno - 1]).strip()


def fn(rel, name, extra=""):
    return (rel, f"Write this function, complete with its body: `{sig(rel, name)}`. {extra}{SPEC[name.split('.')[-1]]}" if name.split(".")[-1] in SPEC
            else f"Write this function, complete with its body: `{sig(rel, name)}`. {extra}")


D, E, C, W, I, S, U = (f"rpg/{m}.py" for m in ("data", "entities", "combat", "world", "inventory", "state", "ui"))
STEPS = [
    (D, "Write two constants: XP_PER_LEVEL = 20 and SAVE_VERSION = 2."),
    (D, "Write MONSTERS, a dict mapping the names goblin, skeleton and ogre to dicts with keys hp, power, armor, xp_reward: goblin 12, 6, 1, 10; skeleton 16, 7, 2, 14; ogre 30, 10, 3, 30."),
    (D, "Write ITEMS, a dict: potion is {'kind': 'heal', 'amount': 8}, elixir is {'kind': 'heal', 'amount': 20}, dagger is {'kind': 'weapon', 'bonus': 2}."),
    (D, "Write DIRECTIONS, a dict mapping n to (0, -1), s to (0, 1), e to (1, 0) and w to (-1, 0)."),
    (D, "Write ROOMS, a dict keyed by (x, y) tuples whose values are dicts with keys title and monster: (0, 0) is 'Entrance Hall' with monster None, (1, 0) is 'Mouldy Cellar' with 'goblin', (1, 1) is 'Bone Pit' with 'skeleton', (0, 1) is 'Ogre Den' with 'ogre'."),
    (E, "Write the imports (dataclass and field from dataclasses; MONSTERS from .data) and three dataclasses: Character with fields name: str, hp: int, max_hp: int, power: int, armor: int; Player(Character) adding pos: tuple = (0, 0), xp: int = 0, level: int = 1, bag: dict = field(default_factory=dict); Monster(Character) adding xp_reward: int = 0."),
    (E, "Write `def make_player(name: str) -> Player:` a level 1 hero with 20 health (and 20 maximum health), power 5 and armor 1."),
    (E, "Write `def make_monster(kind: str) -> Monster:` a new monster built from the entry for that kind in the monster table, at full health: its name is the kind, and both its hp and its max hp are the entry's hp (pass every field of the class: name, hp, max_hp, power, armor, xp_reward)."),
    (C, "Write the imports: XP_PER_LEVEL from .data, and Monster and Player from .entities."),
    (C, "Write `def is_dead(c) -> bool:` true when its health is zero or below."),
    fn(C, "damage"), fn(C, "strike"), fn(C, "gain_xp"), fn(C, "fight_round"),
    (W, "Write the imports: DIRECTIONS and ROOMS from .data; Monster, Player and make_monster from .entities."),
    fn(W, "move"), fn(W, "spawn_monster"),
    (I, "Write the imports: ITEMS from .data and Player from .entities."),
    (I, "Write `def add_item(player: Player, item: str, count: int = 1) -> None:` add count of the item to the hero's bag; raise ValueError if the item is not in the item table."),
    fn(I, "use_item"),
    (I, "Write `def describe_inventory(player: Player) -> str:` the bag as '<name> x<count>' entries sorted by name and joined with ', ', or the word nothing when the bag is empty."),
    (S, "Write the imports: json, dataclass, asdict and field (dataclasses), SAVE_VERSION from .data, Monster, Player and make_player from .entities, spawn_monster from .world."),
    (S, "Write a dataclass GameState with fields player: Player, monster: Monster | None = None, log: list = field(default_factory=list)."),
    (S, "Write `def new_game(name: str) -> GameState:` a new hero, with the monster of the hero's starting room, if any."),
    fn(S, "save_state"), fn(S, "load_state"),
    (U, "Write the imports: App and ComposeResult from textual.app; Footer and Static from textual.widgets; fight_round and is_dead from .combat; describe_inventory and use_item from .inventory; new_game from .state; move and spawn_monster from .world."),
    (U, "Write `class CryptApp(App):` with BINDINGS = a Python list of 3-tuples (key, action, label), not a dict: [('n', \"go('n')\", 'North'), ('s', \"go('s')\", 'South'), ('e', \"go('e')\", 'East'), ('w', \"go('w')\", 'West'), ('f', 'fight', 'Fight'), ('u', 'use', 'Use potion'), ('q', 'quit', 'Quit')] and `def __init__(self, name='Hero'):` that calls super().__init__() and stores a new game for that name in self.state."),
    (U, "Inside the class CryptApp, write `def compose(self) -> ComposeResult:` yielding a Static with id 'stats', a Static with id 'log', then a Footer()."),
    (U, "Inside the class CryptApp, write `def say(self, text: str) -> None:` append the text to the game's log, show the last 8 log lines joined by newlines in the Static with id 'log' (query_one('#log', Static).update(...)), then call self.refresh_stats()."),
    (U, "Inside the class CryptApp, write `def on_mount(self) -> None:` that says 'You stand in the Entrance Hall.'"),
    fn(U, "CryptApp.refresh_stats", "Inside the class CryptApp. "), fn(U, "CryptApp.action_go", "Inside the class CryptApp. "), fn(U, "CryptApp.action_fight", "Inside the class CryptApp. "),
    (U, "Inside the class CryptApp, write `def action_use(self) -> None:` say the result of using a potion from the hero's bag."),
]

# Wording a 3B model needs: it breaks string literals (f-strings, backslashes) inside tool-call JSON, so ask for plain concatenation.
HINTS = {"fight_round": " Start the list with the line returned by the existing strike function for the hero hitting the monster; if the monster survived, append the line returned by strike for the monster hitting the hero. Build each line by joining pieces with + and str(); use no f-strings and no backslashes.",
         "use_item": " Join the pieces of each returned text with +; use no f-strings and no backslashes."}
STEPS = [(f, r + next((h for k, h in HINTS.items() if f"def {k}(" in r[:120]), "")) for f, r in STEPS]



HEAD = re.compile(r"`((?:async )?def [^`]*|class [^`]*)`")


def placeholder(request, indent):
    """What the model is asked to replace: a stub of the definition when the request names one (so its def line is part of the lock), else a comment."""
    m = HEAD.search(request[:160])
    if not m:
        return f"{indent}{PLACE}"
    head = m.group(1).strip()
    return f"{indent}{head}\n{indent}    " + ("pass" if head.startswith("class") else "raise NotImplementedError")


def audit(work):
    """(step, sub) pairs whose requested definition is not in its file: a step can 'save' without defining what it was asked for."""
    missing = set()
    ix = Index()
    ix.update(work)
    for n, (rel, request) in enumerate(STEPS, 1):
        for k, req in enumerate(expand(request)):
            m = HEAD.search(req[:160])
            if not m:
                continue
            name = re.match(r"(?:async )?(?:def|class) (\w+)", m.group(1)).group(1)
            try:
                tree = ast.parse((work / rel).read_text())
            except (OSError, SyntaxError):
                missing.add((n, k)); continue
            top = tree.body + [m for c in tree.body if isinstance(c, ast.ClassDef) for m in c.body]  # a def nested in another function is dead code
            if not any(isinstance(x, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and x.name == name for x in top):
                missing.add((n, k))
            elif any(fn == name for _, fn, _ in undefined_in_functions((work / rel).read_text())):  # defined, but it uses names nothing defines
                missing.add((n, k))
            else:  # defined, but it calls something of the project with arguments that cannot fit
                text = (work / rel).read_text()
                node = next(x for x in top if isinstance(x, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and x.name == name)
                stub = isinstance(node, ast.FunctionDef) and len(node.body) == 1 and isinstance(node.body[0], ast.Raise) and "NotImplementedError" in ast.unparse(node.body[0])
                if stub or bad_call(rel, text, node.lineno, node.end_lineno, ix) or import_name_problem(rel, text, node.lineno, node.end_lineno, ix):
                    missing.add((n, k))
    return missing


def remove_definition(path, name):
    """Cut an existing (broken) definition out of the file so the retry writes it once. Returns True if something was removed."""
    text = path.read_text()
    try:
        tree = ast.parse(text)
        top = tree.body + [m for c in tree.body if isinstance(c, ast.ClassDef) for m in c.body]
        nodes = [x for x in top if isinstance(x, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and x.name == name]
    except SyntaxError:
        return False
    if not nodes:
        return False
    node = nodes[-1]
    lines = text.splitlines()
    del lines[node.lineno - 1 : node.end_lineno]
    path.write_text("\n".join(lines).rstrip("\n") + "\n")
    return True


def expand(request):
    """A request that bundles several definitions is too big for the model in one go: split it, imports first."""
    if request.startswith("Write the imports (dataclass"):
        return ["Write the imports: dataclass and field from dataclasses, and MONSTERS from .data.",
                "Write the dataclass Character (use the @dataclass decorator) with fields name: str, hp: int, max_hp: int, power: int, armor: int.",
                "Write the dataclass Player (use the @dataclass decorator), a subclass of Character, adding fields pos: tuple = (0, 0), xp: int = 0, level: int = 1, bag: dict = field(default_factory=dict).",
                "Write the dataclass Monster (use the @dataclass decorator), a subclass of Character, adding the field xp_reward: int = 0."]
    if request.startswith("Write this function, complete with its body: `def use_item"):
        return ["Write `def apply_effect(player: Player, spec: dict) -> None:` spec is one entry of the item table. If its kind is 'heal', restore its healing amount to the hero but never above maximum health; otherwise add its bonus to the hero's attack power.",
                request.replace("A healing item restores its healing amount but never above maximum health; a weapon adds its bonus to attack power.", "Apply the item's table entry to the hero with the helper function written just above.")]
    return [request]


events = []  # the daemon's events for the step that just ran, kept in build.json to see why a step failed


async def step(ws, p, rel, request, nlines=1):
    line = p.read_text().count("\n")
    await ws.send(json.dumps(dict(type="prompt", ref="r", path=rel, start=line - nlines + 1, end=line, mode="strict", edit="replace", think=T.THINK, attempts=2, context="index", prompt=request)))
    events.clear()
    while True:
        m = json.loads(await asyncio.wait_for(ws.recv(), 900))
        if m["type"] == "event": events.append(m["text"][:300])
        if m["type"] == "proposal":
            if m.get("malformed"): return "malformed"
            cur = p.read_text()
            await ws.send(json.dumps(dict(type="file.save", ref="r", path=rel, text=apply_lines(cur, m["start"], m["end"], m["new_text"]), disk_hash=text_hash(cur), source="proposal", summary=m["summary"])))
        if m["type"] in ("saved", "no_proposal", "error"): return m["type"]


async def main(work, url):
    work = Path(work)
    resume = os.environ.get("RESUME") and (work / "build.json").exists()  # RESUME=1: keep the folder, retry only the steps that were not saved
    old = {i: x for i, x in enumerate(json.loads((work / "build.json").read_text()))} if resume else {}
    if not resume:
        shutil.rmtree(work, ignore_errors=True); work.mkdir(parents=True)
        (work / "rpg").mkdir(); (work / "rpg/__init__.py").write_text("")
    done = {(x["step"], x.get("sub", 0)) for x in old.values() if x["status"] == "saved"}  # sub-steps that already saved: never written twice
    if resume and os.environ.get("REDO_FILE"):  # start one module over: empty the file and run all of its steps again
        (work / os.environ["REDO_FILE"]).write_text("")
        done = {key for key in done if STEPS[key[0] - 1][0] != os.environ["REDO_FILE"]}
    if resume and os.environ.get("REDO_STEPS"):  # steps that saved but whose function the hidden tests fail
        redo = {int(x) for x in os.environ["REDO_STEPS"].split(",")}
        done = {key for key in done if key[0] not in redo}
    feedback = {}
    if resume and os.environ.get("FEEDBACK"):  # run the hidden tests; redo the function each failing test names, quoting its error line
        out = subprocess.run([sys.executable, "-m", "pytest", str(T.HERE / "tests"), "-q", "-p", "no:cacheprovider", "-c", "/dev/null", "--rootdir", str(work), "-o", "asyncio_mode=auto", "--tb=line", "-rf"],
                             cwd=work, env={**os.environ, "PYTHONPATH": str(work)}, capture_output=True, text=True).stdout
        # each failure's last line is `file:line: Error: text`; when that file is the project's, blame the function that contains the line
        failed = re.findall(r"^FAILED \S+::(\w+)", out, re.M)  # same order as the one-line tracebacks
        names = {re.match(r"(?:async )?def (\w+)", HEAD.search(q[:160]).group(1)).group(1): n for n, (r, q) in enumerate(STEPS, 1) if HEAD.search(q[:160]) and HEAD.search(q[:160]).group(1).startswith(("def ", "async def "))}
        for test, (path, line, err) in zip(failed, re.findall(r"^(/.*?):(\d+): (.*)$", out.split("short test summary")[0], re.M)):
            if not path.startswith(str(work)):  # the failing line is inside a test: blame the function the test is named for
                hit = [k for k in names if re.search(rf"(^|_){k}(_|$)", test)]
                if hit:
                    feedback.setdefault(names[max(hit, key=len)], err[:160])
                continue
            rel = str(Path(path).relative_to(work))
            try:
                tree = ast.parse(Path(path).read_text())
            except (OSError, SyntaxError):
                continue
            fns = [x for x in ast.walk(tree) if isinstance(x, (ast.FunctionDef, ast.AsyncFunctionDef)) and x.lineno <= int(line) <= x.end_lineno]
            name = min(fns, key=lambda x: x.end_lineno - x.lineno).name if fns else None
            for n, (r, request) in enumerate(STEPS, 1):
                h = HEAD.search(request[:160])
                if name and r == rel and h and re.match(r"(?:async )?def (\w+)", h.group(1)) and re.match(r"(?:async )?def (\w+)", h.group(1)).group(1) == name:
                    feedback.setdefault(n, err[:160])
        done = {key for key in done if key[0] not in feedback}
    done -= audit(work) if resume else set()  # "saved" is not enough: the definition must exist
    plan = [(n, k, rel, req + (f" A test of the previous version failed with: {feedback[n]}" if n in feedback else "")) for n, (rel, request) in enumerate(STEPS, 1) for k, req in enumerate(expand(request)) if (n, k) not in done]
    d = Daemon(work, Model(url))
    log, t0 = [], time.time()
    async with websockets.serve(d.serve, "localhost", 0) as srv, websockets.connect(f"ws://localhost:{srv.sockets[0].getsockname()[1]}") as ws:
        for n, k, rel, request in plan:
            p = work / rel
            m = HEAD.search(request[:160])
            if resume and m and p.exists():  # a retry replaces whatever broken version is there
                remove_definition(p, re.match(r"(?:async )?(?:def|class) (\w+)", m.group(1)).group(1))
            cur = p.read_text() if p.exists() else ""
            indent = "    " if rel == U and n > T_CLASS_AT else ""
            ph = placeholder(request, indent)
            cur = cur.rstrip("\n")
            for old_ph in (ph, f"{indent}{PLACE}"):  # a failed earlier step leaves its placeholder behind: remove it
                if cur.endswith(old_ph):
                    cur = cur[: -len(old_ph)].rstrip("\n")
            cur = "\n".join(l for l in cur.splitlines() if l.strip() != PLACE).rstrip("\n")
            for attempt in (1, 2):  # the second try only if the model server dropped out (status "error")
                p.write_text((cur + "\n\n\n" if cur else "") + ph + "\n")
                status = await step(ws, p, rel, request, nlines=ph.count("\n") + 1)
                if status != "error": break
                await asyncio.sleep(60)
            log.append(dict(step=n, sub=k, file=rel, status=status, request=request[:90], events=list(events)[-6:]))
            print(f"step {n:2}/{len(STEPS)} {rel:15} {status:12} {int(time.time() - t0)}s", flush=True)
    for rel in {r for r, _ in STEPS}:  # drop any placeholder that is still there
        p = work / rel; p.write_text("\n".join(l for l in p.read_text().splitlines() if l.strip() != PLACE) + "\n")
    merged = {(x["step"], x.get("sub", 0)): x for x in old.values() if x["status"] == "saved"}
    merged.update({(x["step"], x["sub"]): x for x in log})
    (work / "build.json").write_text(json.dumps([merged[k] for k in sorted(merged)], indent=1))
    r = subprocess.run([sys.executable, "-m", "pytest", str(T.HERE / "tests"), "-q", "-p", "no:cacheprovider", "-c", "/dev/null", "--rootdir", str(work), "-o", "asyncio_mode=auto", "--tb=line"],
                       cwd=work, env=os.environ | {"PYTHONPATH": str(work)}, capture_output=True, text=True, timeout=300)
    print(r.stdout[-1800:])
    gone = sorted(audit(work))
    if gone:
        print("DEFINITIONS MISSING for steps (step, sub):", gone)
    ok = sum(all(m["status"] == "saved" for k, m in merged.items() if k[0] == n) and any(k[0] == n for k in merged) for n in range(1, len(STEPS) + 1))
    print(f"BUILD: {ok}/{len(STEPS)} steps saved; hidden tests: {r.stdout.strip().splitlines()[-1] if r.stdout.strip() else r.stderr[-200:]}")

T_CLASS_AT = next(i for i, (r, q) in enumerate(STEPS, 1) if r == U and q.startswith("Write `class CryptApp"))
if __name__ == "__main__":
    asyncio.run(main(sys.argv[1], sys.argv[2] if len(sys.argv) > 2 else "http://localhost:8081"))
