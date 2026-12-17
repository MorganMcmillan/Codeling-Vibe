"""Does indexed context help a small model? One arm of the Crypt experiment.
Usage: [THINK=512] [STEPS=damage,move] PYTHONPATH=. uv run python scripts/rpg_trials.py ARM REPS OUTDIR [MODEL_URL|oracle|garbage]
ARM is the daemon's `context` mode: none | file | index. Each step starts from the reference project with ONE function replaced by a stub;
the model edits it through a real daemon; the hidden tests in scripts/rpg/tests then judge the result. Appends to OUTDIR/results.jsonl."""
import ast, asyncio, json, os, shutil, subprocess, sys, time, websockets
from pathlib import Path
from codeling.agent import Model
from codeling.daemon import Daemon
from codeling.locks import apply_lines, text_hash

HERE = Path(__file__).parent / "rpg"
THINK = int(os.environ.get("THINK", "512"))

# (step id, file, function (Class.method for methods), hidden-test prefix, request). Requests describe behaviour only: they never name
# another module's symbols or fields, so exact names can only come from context.
STEPS = [
    ("damage", "rpg/combat.py", "damage", "test_damage", "A hit does the attacker's attack power minus the defender's armor, but never less than 1. Return that number."),
    ("strike", "rpg/combat.py", "strike", "test_strike", "The attacker hits the defender: reduce the defender's health by what one hit does (use the helper that computes it), never below zero, and return the text '<attacker name> hits <defender name> for <n>'."),
    ("gain_xp", "rpg/combat.py", "gain_xp", "test_gain_xp", "Add the experience. A level needs the project's experience-per-level setting times the current level. While enough experience is collected, spend it, raise the level by one, add 5 to maximum health, restore health fully and add 1 to attack power. Return True if any level was gained."),
    ("fight_round", "rpg/combat.py", "fight_round", "test_fight_round", "One exchange of blows: the hero strikes first. If the monster is then dead, add the line '<monster name> dies', give the hero the monster's reward experience, and add '<hero name> reaches level <n>' if that gained a level. If the monster survived it strikes back instead. Return the log lines."),
    ("move", "rpg/world.py", "move", "test_move", "Walk the hero one step in the direction given by the key. If the new position is not a room return 'You cannot go that way'; otherwise update the hero's position and return 'You enter the <room title>'."),
    ("spawn_monster", "rpg/world.py", "spawn_monster", "test_spawn_monster", "Return a new monster for the room at this position, or None when the room has no monster or there is no such room."),
    ("use_item", "rpg/inventory.py", "use_item", "test_use_item", "Use one item from the hero's bag. If there is none return 'You have no <item>'. A healing item restores its healing amount but never above maximum health; a weapon adds its bonus to attack power. Remove one from the bag (delete the entry when it reaches zero) and return 'You use the <item>'."),
    ("save_state", "rpg/state.py", "save_state", "test_save_state", "Write the game to the JSON file at the path, as an object with keys version (the project's save format version), player (all the hero's fields), monster (all its fields, or null) and log."),
    ("load_state", "rpg/state.py", "load_state", "test_load_state", "Read a game written by the save function in this file. Raise ValueError if the saved version is not the current one. The hero's position must come back as a tuple."),
    ("refresh_stats", "rpg/ui.py", "CryptApp.refresh_stats", "test_ui_refresh_stats", "Update the stats line (the widget with id stats) to '<hero name> L<level> HP <health>/<maximum health> XP <experience> at <position>  bag: <description of the bag>', followed by '  vs <monster name> <health>/<maximum health>' when there is a monster."),
    ("action_go", "rpg/ui.py", "CryptApp.action_go", "test_ui_action_go", "Walk the hero in the given direction key, unless a monster is in the room: then say 'The <monster name> blocks your way' and stay. After walking, say what happened and bring the new room's monster, if any, into the game."),
    ("action_fight", "rpg/ui.py", "CryptApp.action_fight", "test_ui_action_fight", "Fight the monster in the room: say 'Nothing to fight' if there is none; otherwise play one round and say every line of it. Remove the monster once it is dead. Say 'You died' if the hero dies."),
]


def find(tree, dotted):
    *cls, fn = dotted.split(".")
    body = next(n for n in tree.body if getattr(n, "name", None) == cls[0]).body if cls else tree.body
    return next(n for n in body if getattr(n, "name", None) == fn)


def stub(text, dotted):
    """Replace one function with its signature + docstring + NotImplementedError. Returns (new text, first line, last line, original source)."""
    lines, node = text.splitlines(), find(ast.parse(text), dotted)
    first = node.body[0]
    head = lines[node.lineno - 1 : first.lineno - 1]  # the def line(s)
    doc = ast.get_docstring(node)
    ind = " " * node.col_offset
    new = head + ([f'{ind}    """{doc}"""'] if doc else []) + [f"{ind}    raise NotImplementedError"]
    out = lines[: node.lineno - 1] + new + lines[node.end_lineno :]
    return "\n".join(out) + "\n", node.lineno, node.lineno + len(new) - 1, "\n".join(lines[node.lineno - 1 : node.end_lineno]) + "\n"


class Scripted:
    """Stands in for the model: always answers with `new_text`."""
    def __init__(self, new_text): self.new_text = new_text
    async def chat(self, messages, tools, think=False, on_delta=None):
        return {"content": "", "tool_calls": [{"id": "1", "function": {"name": "edit_range", "arguments": {"new_text": self.new_text}}}]}


def score(work, prefix):
    r = subprocess.run([sys.executable, "-m", "pytest", str(HERE / "tests"), "-q", "-p", "no:cacheprovider", "-c", "/dev/null", "--rootdir", str(work), "-o", "asyncio_mode=auto",
                        "-k", prefix, "--tb=line", "-x"], cwd=work, env=os.environ | {"PYTHONPATH": str(work)}, capture_output=True, text=True, timeout=120)
    last = [l for l in r.stdout.splitlines() if l.strip()][-1:] or [r.stderr[-200:]]
    return r.returncode == 0, last[0]


async def trial(arm, rep, step, out, model_arg):
    sid, rel, dotted, prefix, request = step
    work = out / f"{arm}_{rep}" / sid
    shutil.rmtree(work, ignore_errors=True)
    shutil.copytree(HERE / "reference", work, ignore=shutil.ignore_patterns("__pycache__"))
    text, start, end, original = stub((work / rel).read_text(), dotted)
    (work / rel).write_text(text)
    model = Scripted(original if model_arg == "oracle" else "def broken_but_valid():\n    return None\n") if model_arg in ("oracle", "garbage") else Model(model_arg)
    d = Daemon(work, model)
    t0, events, status = time.time(), [], "?"
    async with websockets.serve(d.serve, "localhost", 0) as srv:
        async with websockets.connect(f"ws://localhost:{srv.sockets[0].getsockname()[1]}") as ws:
            await ws.send(json.dumps(dict(type="prompt", ref="r", path=rel, start=start, end=end, mode="strict", edit="replace", think=THINK, attempts=2, context=arm, prompt=request)))
            while True:
                m = json.loads(await asyncio.wait_for(ws.recv(), 900))
                if m["type"] == "event": events.append(m["text"][:200])
                if m["type"] == "proposal":
                    if m.get("malformed"): status = "malformed"; break
                    cur = (work / rel).read_text()
                    await ws.send(json.dumps(dict(type="file.save", ref="r", path=rel, text=apply_lines(cur, m["start"], m["end"], m["new_text"]), disk_hash=text_hash(cur), source="proposal", summary=m["summary"])))
                if m["type"] in ("saved", "no_proposal", "error"):
                    status = m["type"]; break
    ok, detail = score(work, prefix) if status == "saved" else (False, status)
    row = dict(arm=arm, rep=rep, step=sid, status=status, passed=ok, detail=detail, seconds=round(time.time() - t0), events=events)
    with open(out / "results.jsonl", "a") as f:
        f.write(json.dumps(row) + "\n")
    print(f"{arm} rep{rep} {sid:14} {'PASS' if ok else 'fail'}  {status}  {detail[:90]}  ({row['seconds']}s)", flush=True)
    return ok


async def main(arm, reps, out, model_arg):
    out = Path(out); out.mkdir(parents=True, exist_ok=True)
    chosen = os.environ.get("STEPS", "").split(",") if os.environ.get("STEPS") else None
    results = [await trial(arm, rep, s, out, model_arg) for rep in range(int(os.environ.get("REP_FROM", 0)), int(reps)) for s in STEPS if not chosen or s[0] in chosen]
    print(f"\nARM {arm}: {sum(results)}/{len(results)} passed")

if __name__ == "__main__":
    asyncio.run(main(sys.argv[1], sys.argv[2], sys.argv[3], sys.argv[4] if len(sys.argv) > 4 else "http://localhost:8081"))
