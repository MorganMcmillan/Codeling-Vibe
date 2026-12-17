import subprocess
import sys

import pytest

import codeling.index as index
from codeling.index import Index, parse

DATA = 'MONSTERS = {"rat": {"hp": 3, "attack": 1}}\nLIMIT = 5\n'
ENTITIES = '''from dataclasses import dataclass


@dataclass
class Character:
    name: str
    hp: int


class Player(Character):
    """The hero."""

    def __init__(self, name):
        self.name = name
        self.xp = 0

    def heal(self, n: int) -> int:
        """Restore hp."""
        return n


async def load():
    pass
'''
COMBAT = '''from .data import MONSTERS
from .entities import Player


def strike(a: Player, b: Player) -> int:
    """One hit."""
    return MONSTERS["rat"]["hp"]


def fight(p, m):
    return strike(p, m)
'''


def make_project(tmp_path):
    root = tmp_path / "proj"
    (root / "pkg").mkdir(parents=True)
    for rel, text in {"pkg/__init__.py": "", "pkg/data.py": DATA, "pkg/entities.py": ENTITIES, "pkg/combat.py": COMBAT}.items():
        (root / rel).write_text(text)
    return root


def by_name(syms):
    return {s["name"]: s for s in syms}


def test_parse_symbols_and_signatures():
    syms, _ = parse(ENTITIES)
    s = by_name(syms)
    assert syms[0]["kind"] == "module"
    assert s["Character"]["kind"] == "class" and s["Character"]["signature"] == "class Character  # fields: name, hp"
    assert s["Player"]["signature"] == "class Player(Character)  # fields: name, xp" and s["Player"]["summary"] == "The hero."
    assert s["heal"]["kind"] == "method" and s["heal"]["signature"] == "def heal(self, n: int) -> int" and s["heal"]["summary"] == "Restore hp."
    assert syms[s["heal"]["parent"]]["name"] == "Player"
    assert s["load"]["kind"] == "function" and s["load"]["signature"] == "async def load()"
    assert (s["heal"]["start"], s["heal"]["end"]) == (17, 19) and s["heal"]["body_hash"]


def test_parse_constants_keep_their_value():
    syms, _ = parse(DATA)
    s = by_name(syms)
    assert s["MONSTERS"]["kind"] == "variable" and s["MONSTERS"]["signature"] == 'MONSTERS = {"rat": {"hp": 3, "attack": 1}}'
    assert s["LIMIT"]["signature"] == "LIMIT = 5"
    long_syms, _ = parse("BIG = {" + ", ".join(f'"k{i}": {i}' for i in range(200)) + "}\n")
    assert len(by_name(long_syms)["BIG"]["signature"]) <= 320  # long values are cut


def test_parse_edges():
    syms, edges = parse(COMBAT)
    names = {(e["kind"], e["dst_name"], e.get("via")) for e in edges}
    assert ("import", ".data", None) in names and ("import", "MONSTERS", ".data") in names and ("import", "Player", ".entities") in names
    src = lambda e: syms[e["src"]]["name"]
    assert any(e["kind"] == "annot" and e["dst_name"] == "Player" and src(e) == "strike" for e in edges)
    assert any(e["kind"] == "ref" and e["dst_name"] == "MONSTERS" and src(e) == "strike" and e["line"] == 7 for e in edges)
    assert any(e["kind"] == "call" and e["dst_name"] == "strike" and src(e) == "fight" for e in edges)
    _, e2 = parse(ENTITIES)
    assert any(e["kind"] == "inherit" and e["dst_name"] == "Character" for e in e2)


def test_parse_of_broken_code_raises_syntax_error():
    with pytest.raises(SyntaxError):
        parse("def f(:\n")


def test_update_is_incremental_and_drops_deleted_files(tmp_path, monkeypatch):
    root = make_project(tmp_path)
    ix = Index()
    assert sorted(ix.update(root)) == ["pkg/__init__.py", "pkg/combat.py", "pkg/data.py", "pkg/entities.py"]
    calls = []
    real = index.parse
    monkeypatch.setattr(index, "parse", lambda t: calls.append(1) or real(t))
    assert ix.update(root) == [] and calls == []  # nothing changed: nothing parsed
    (root / "pkg/data.py").write_text(DATA + "EXTRA = 1\n")
    assert ix.update(root) == ["pkg/data.py"] and len(calls) == 1
    assert any(r["name"] == "EXTRA" for r in ix.outline("pkg/data.py"))
    (root / "pkg/data.py").unlink()
    assert ix.update(root) == [] and ix.outline("pkg/data.py") == []  # gone, and its symbols with it
    assert ix.db.execute("SELECT count(*) FROM symbols s LEFT JOIN files f ON f.id = s.file_id WHERE f.id IS NULL").fetchone()[0] == 0


def test_a_file_that_stops_parsing_keeps_its_old_symbols(tmp_path):
    root = make_project(tmp_path)
    ix = Index()
    ix.update(root)
    (root / "pkg/combat.py").write_text("def broken(:\n")
    assert ix.update(root) == []
    assert any(r["name"] == "strike" for r in ix.outline("pkg/combat.py"))


def test_edges_resolve_through_imports_and_ambiguity_stays_unresolved(tmp_path):
    root = make_project(tmp_path)
    (root / "pkg/other.py").write_text("def strike(x):\n    return x\n\n\ndef use():\n    return strike(1)\n")  # a second `strike`, not imported by combat
    (root / "pkg/twin.py").write_text("def helper():\n    pass\n")
    (root / "pkg/twin2.py").write_text("def helper():\n    pass\n\n\ndef go():\n    helper()\n")
    ix = Index()
    ix.update(root)
    fight = ix.find("pkg/combat.py", "fight")
    callee = ix.neighbours(fight["id"])["callees"]
    assert [(c["path"], c["name"]) for c in callee] == [("pkg/combat.py", "strike")]  # same file wins over pkg/other.py
    strike = ix.find("pkg/combat.py", "strike")
    assert {c["name"] for c in ix.neighbours(strike["id"])["callees"]} == {"MONSTERS", "Player"}  # a constant (ref) and a class (annotation), both via the imports
    assert {(c["path"], c["name"]) for c in ix.neighbours(strike["id"])["callers"]} == {("pkg/combat.py", "fight")}
    go = ix.find("pkg/twin2.py", "go")
    assert [c["path"] for c in ix.neighbours(go["id"])["callees"]] == ["pkg/twin2.py"]  # defined in its own file
    (root / "pkg/twin2.py").write_text("def go():\n    helper()\n")  # none in its own file or imports ...
    (root / "pkg/twin3.py").write_text("def helper():\n    pass\n")  # ... and two elsewhere (twin.py, twin3.py)
    ix.update(root)
    assert ix.neighbours(ix.find("pkg/twin2.py", "go")["id"])["callees"] == []  # ambiguous: left unresolved, not guessed


def test_search_ranks_name_matches_first(tmp_path):
    ix = Index()
    ix.update(make_project(tmp_path))
    hits = ix.search("how much damage does one strike deal", limit=3)
    assert hits[0]["name"] == "strike"
    assert [h["name"] for h in ix.search("heal the player hp")][:1] == ["heal"]
    assert ix.search("zzz") == []


def test_m1_acceptance_change_save_contact():
    """DESIGN.md M1: the smallest symbol set for "change save_contact" on the sample project."""
    ix = Index()
    ix.update("sample_project")
    sc = ix.find("contacts.py", "save_contact")
    near = ix.neighbours(sc["id"])
    assert {(c["path"], c["name"]) for c in near["callees"]} == {("contacts.py", "load_contacts"), ("contacts.py", "DB")}
    assert near["callers"] == []
    assert sc["signature"] == "def save_contact(name, phone, email=None)"


def test_repo_map_lists_public_top_level_symbols_within_budget(tmp_path):
    ix = Index()
    ix.update(make_project(tmp_path))
    m = ix.repo_map(budget=10_000)
    assert "pkg/data.py" in m and "MONSTERS" in m and "def strike(a: Player, b: Player) -> int" in m and "class Player(Character)" in m
    assert len(ix.repo_map(budget=120)) <= 120
    assert ix.repo_map(budget=10_000, focus=["pkg/entities.py"]).index("pkg/entities.py") < ix.repo_map(budget=10_000, focus=["pkg/entities.py"]).index("pkg/combat.py")


def lines_of(text, needle):
    return next(i + 1 for i, l in enumerate(text.splitlines()) if needle in l)


def test_context_for_gives_what_the_locked_lines_use_and_never_the_lock(tmp_path):
    root = make_project(tmp_path)
    ix = Index()
    ix.update(root)
    src = (root / "pkg/combat.py").read_text()
    s = lines_of(src, "def strike")
    e = lines_of(src, 'return MONSTERS') + 0
    ctx = ix.context_for("pkg/combat.py", src, s, e, prompt="work out damage")
    assert "MONSTERS = " in ctx and '"rat"' in ctx  # a constant used in the locked lines, with its value
    assert "class Player(Character)  # fields: name, xp" in ctx and "pkg/entities.py" in ctx  # annotated class: its signature and fields
    assert "def fight(p, m)" in ctx  # same-file definition outside the lock
    assert "def strike" not in ctx and "One hit." not in ctx  # nothing from the locked lines themselves
    assert "from .data import MONSTERS" in ctx  # the file's header
    assert ctx == ix.context_for("pkg/combat.py", src, s, e, prompt="work out damage")  # deterministic


def test_context_for_uses_the_buffer_for_the_current_file_and_the_db_for_the_rest(tmp_path):
    root = make_project(tmp_path)
    ix = Index()
    ix.update(root)
    src = (root / "pkg/combat.py").read_text()
    edited = src + "\n\ndef newly_typed(x):\n    return x\n"  # unsaved edit: not in the index yet
    s = lines_of(edited, "def strike")
    ctx = ix.context_for("pkg/combat.py", edited, s, s + 3)
    assert "def newly_typed(x)" in ctx


def test_context_for_respects_the_budget_and_orders_by_priority(tmp_path):
    root = make_project(tmp_path)
    for i in range(30):
        (root / f"pkg/extra{i}.py").write_text(f"def helper_{i}(a, b):\n    '''Does thing {i}.'''\n    return a\n")
    ix = Index()
    ix.update(root)
    src = (root / "pkg/combat.py").read_text()
    s = lines_of(src, "def strike")
    small = ix.context_for("pkg/combat.py", src, s, s + 3, prompt="helper", budget=700)
    big = ix.context_for("pkg/combat.py", src, s, s + 3, prompt="helper", budget=6000)
    assert len(small) <= 700 and len(big) <= 6000 and len(big) > len(small)
    assert "MONSTERS = " in small  # the most relevant part survives a small budget
    assert big.index("MONSTERS = ") < big.index("helper_")  # used-by-the-lines before prompt-word matches


def test_context_for_in_an_empty_file_falls_back_to_the_project_map(tmp_path):
    root = make_project(tmp_path)
    (root / "pkg/new.py").write_text("")
    ix = Index()
    ix.update(root)
    ctx = ix.context_for("pkg/new.py", "\n", 1, 1, prompt="strike the monster")
    assert "def strike(a: Player, b: Player) -> int" in ctx


def test_command_line_outline_search_and_context(tmp_path):
    root = make_project(tmp_path)
    run = lambda *a: subprocess.run([sys.executable, "-m", "codeling.index", str(root), *a], capture_output=True, text=True, check=True).stdout
    assert "def strike(a: Player, b: Player) -> int" in run("--outline", "pkg/combat.py")
    assert "strike" in run("--search", "strike damage")
    assert "MONSTERS = " in run("--context", "pkg/combat.py", "5", "8")


def test_import_problem_names_the_right_module(tmp_path):
    files = {"rpg/__init__.py", "rpg/data.py", "rpg/inventory.py", "app.py"}
    ok = lambda src, mod: index.import_problem(src, mod, files)
    assert ok("rpg/inventory.py", ".data") is None and ok("rpg/inventory.py", "rpg.data") is None and ok("app.py", "rpg") is None
    assert ok("rpg/inventory.py", "json") is None and ok("rpg/inventory.py", "textual.app") is None  # stdlib / installed
    assert "rpg/data.py" in ok("rpg/inventory.py", "data") and "`rpg.data`" in ok("rpg/inventory.py", "data")  # the usual slip
    assert ok("app.py", "pygame_not_installed_here") is None  # an unknown name is a library this environment lacks, not a mistake
    assert ok("rpg/inventory.py", "rpg.data.DIRECTIONS") and ok("rpg/inventory.py", ".missing")
    assert ok("rpg/inventory.py", ".") is None


CALLS = {
    "pkg/__init__.py": "",
    "pkg/entities.py": '''from dataclasses import dataclass, field


@dataclass
class Character:
    name: str
    hp: int
    power: int = 1


@dataclass
class Player(Character):
    xp: int = 0
    bag: dict = field(default_factory=dict)


class Plain:
    def __init__(self, a, b=2, *rest):
        self.a = a


class Child(Plain):
    pass


class Empty:
    pass


def helper(x, y=1, *, key):
    return x
''',
}


def call_ix(tmp_path):
    root = tmp_path / "calls"
    (root / "pkg").mkdir(parents=True)
    for rel, text in CALLS.items():
        (root / rel).write_text(text)
    ix = Index()
    ix.update(root)
    return ix


def problem(ix, code, path="pkg/use.py"):
    return index.bad_call(path, code, 1, len(code.splitlines()), ix)


def test_bad_call_checks_constructors_functions_and_inheritance(tmp_path):
    ix = call_ix(tmp_path)
    assert problem(ix, "Player('a', 1)\nPlayer('a', 1, 2, 3, {})\nPlayer(name='a', hp=1, bag={})\n") is None  # inherited fields come first
    bad = problem(ix, "def make(name):\n    return Player(name)\n")
    assert "Player(name)" in bad and "hp" in bad and "line 2" in bad
    assert "unexpected keyword" in problem(ix, "Player('a', 1, speed=3)\n")
    assert problem(ix, "Plain(1)\nPlain(1, 2, 3, 4)\nChild(1, b=3)\n") is None  # __init__ with *rest; a subclass inherits __init__
    assert problem(ix, "Plain()\n") and problem(ix, "Child()\n")
    assert problem(ix, "Empty()\n") is None and problem(ix, "Empty(1)\n")
    assert problem(ix, "helper(1, key=2)\nhelper(1, 2, key=3)\n") is None and problem(ix, "helper(1, 2)\n")  # keyword-only
    assert problem(ix, "print(1, 2, 3)\nlen([])\nSomething(1, 2)\n") is None  # builtins and unknown names are not judged
    assert problem(ix, "Player(*args)\nhelper(**kw)\n") is None  # cannot tell


def test_bad_call_uses_the_edited_file_not_the_stale_index_and_skips_shadowed_names(tmp_path):
    ix = call_ix(tmp_path)
    new = "def helper(a):\n    return a\n\n\nhelper(1)\n"  # this file defines its own helper: the index's helper is irrelevant
    assert problem(ix, new, "pkg/entities.py") is None
    assert problem(ix, new + "helper(1, 2)\n", "pkg/entities.py")
    assert problem(ix, "def f(Player):\n    return Player(1, 2, 3, 4, 5, 6, 7)\n") is None  # a parameter shadows the class
    assert problem(ix, "def f():\n    helper = lambda: 1\n    return helper()\n") is None
    assert problem(ix, "def f():\n    return 1\n\n\ndef g():\n    return f(1)\n")  # own-file function called wrongly
    only_edited = index.bad_call("pkg/use.py", "Player('a')\nPlayer('a', 1)\n", 2, 2, ix)
    assert only_edited is None  # only calls on the edited lines are judged


def test_import_name_problem_names_what_the_module_really_defines(tmp_path):
    ix = call_ix(tmp_path)
    check = lambda code: index.import_name_problem("pkg/use.py", code, 1, len(code.splitlines()), ix)
    assert check("from pkg.entities import Player, Character, helper\nfrom dataclasses import dataclass\nfrom pkg import entities\n") is None
    bad = check("from pkg.entities import Rooms\n")
    assert "Rooms" in bad and "Player" in bad and "line 1" in bad
    assert check("from pkg.nowhere import X\nimport os\n") is None  # an unknown module is import_problem's job
    assert check("from pkg.entities import *\n") is None


def test_bad_call_catches_a_method_the_annotated_class_does_not_have(tmp_path):
    ix = call_ix(tmp_path)
    bad = problem(ix, "def f(p: Player):\n    return p.is_alive()\n")
    assert "Player has no `is_alive`" in bad and "hp" in bad and "name" in bad  # lists real members, inherited ones too
    assert "Player has no `health`" in problem(ix, "def f(p: Player):\n    p.health = 3\n")  # reads and writes
    assert problem(ix, "def f(p: Player):\n    return p.xp + p.hp\n") is None
    assert problem(ix, "def f(p: Plain):\n    return p.a\n") is None
    assert problem(ix, "def f(x: list, y):\n    return x.append(y.anything())\n") is None  # not a project class / no annotation


def test_import_line_names_the_one_file_that_defines_a_name(tmp_path):
    ix = call_ix(tmp_path)
    assert ix.import_line("Player", "pkg/use.py") == "from pkg.entities import Player"
    assert ix.import_line("helper", "pkg/entities.py") is None  # defined in the file itself
    assert ix.import_line("Nothing", "pkg/use.py") is None
