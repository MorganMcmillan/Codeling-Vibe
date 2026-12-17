"""A small code index (DESIGN.md M1): files, symbols and edges in SQLite, plus the context a small model is fed.

`parse` is the only place that touches `ast`; swap it for tree-sitter later."""

import argparse
import ast
import importlib.util
import json
import inspect
import re
import sqlite3
import sys
from pathlib import Path, PurePosixPath

from codeling.locks import text_hash

SKIP = {".git", ".venv", "__pycache__", "node_modules"}
VALUE_CAP = 300
STOP = set("a an and at be by do does for from how in is it of on one much that the this to with".split())

SCHEMA = """
CREATE TABLE files (id INTEGER PRIMARY KEY, path TEXT UNIQUE, hash TEXT, lang TEXT, size INTEGER);
CREATE TABLE symbols (id INTEGER PRIMARY KEY, file_id INTEGER REFERENCES files(id) ON DELETE CASCADE, parent_id INTEGER,
  name TEXT, kind TEXT, signature TEXT, start_line INTEGER, end_line INTEGER, body_hash TEXT, summary TEXT, meta TEXT);
CREATE TABLE edges (id INTEGER PRIMARY KEY, src_id INTEGER REFERENCES symbols(id) ON DELETE CASCADE, dst_name TEXT,
  dst_id INTEGER REFERENCES symbols(id) ON DELETE SET NULL, kind TEXT, via TEXT, line INTEGER);
CREATE INDEX symbols_name ON symbols(name);
CREATE INDEX edges_dst ON edges(dst_id);
"""


def class_meta(node: ast.ClassDef) -> dict:
    """What it takes to construct the class: base names, whether it is a @dataclass, its annotated fields (and whether each has a default),
    and the parameters of its own __init__ if it has one."""
    def named(d):
        d = d.func if isinstance(d, ast.Call) else d
        return (d.id if isinstance(d, ast.Name) else d.attr if isinstance(d, ast.Attribute) else "")

    def has_default(v):
        if v is None:
            return False
        if isinstance(v, ast.Call) and named(v) == "field":
            return any(k.arg in ("default", "default_factory") for k in v.keywords)
        return True

    init = next((f for f in node.body if isinstance(f, ast.FunctionDef) and f.name == "__init__"), None)
    return dict(bases=[ast.unparse(b) for b in node.bases], dataclass=any(named(d) == "dataclass" for d in node.decorator_list),
                own_fields=[[t.target.id, has_default(t.value)] for t in node.body if isinstance(t, ast.AnnAssign) and isinstance(t.target, ast.Name)],
                init=ast.unparse(init.args) if init else None)


def parse(text: str):
    """Source text -> (symbols, edges). Symbols are dicts (index 0 is the module); edges point at symbols by index. Raises SyntaxError."""
    tree = ast.parse(text)
    lines = text.splitlines()
    syms = [dict(kind="module", name="<module>", signature="", summary="", start=1, end=max(1, len(lines)), parent=None, body_hash="")]
    edges = {}

    def edge(src, kind, dst, line, via=None):
        edges.setdefault((src, kind, dst, via), dict(src=src, kind=kind, dst_name=dst, line=line, via=via))

    def add(node, kind, name, signature, parent, meta=None):
        syms.append(dict(kind=kind, meta=meta, name=name, signature=signature, start=node.lineno, end=node.end_lineno, parent=parent,
                         summary=((ast.get_docstring(node) if kind != "variable" else "") or "").strip().split("\n")[0],
                         body_hash=text_hash("\n".join(lines[node.lineno - 1 : node.end_lineno]))))
        return len(syms) - 1

    def scan(node, src):
        """Record what the code under `node` refers to, attributed to symbol `src`."""
        for n in ast.walk(node):
            if isinstance(n, ast.Call):
                f = n.func
                if isinstance(f, ast.Name):
                    edge(src, "call", f.id, n.lineno)
                elif isinstance(f, ast.Attribute):
                    edge(src, "method", f.attr, n.lineno)
            elif isinstance(n, ast.Name) and isinstance(n.ctx, ast.Load) and n.id.isupper():
                edge(src, "ref", n.id, n.lineno)
            elif isinstance(n, ast.arg) and n.annotation is not None:
                for a in ast.walk(n.annotation):
                    if isinstance(a, ast.Name):
                        edge(src, "annot", a.id, n.lineno)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.returns is not None:
            for a in ast.walk(node.returns):
                if isinstance(a, ast.Name):
                    edge(src, "annot", a.id, node.lineno)

    def function(node, parent):
        sig = f"{'async ' if isinstance(node, ast.AsyncFunctionDef) else ''}def {node.name}({ast.unparse(node.args)})"
        if node.returns is not None:
            sig += f" -> {ast.unparse(node.returns)}"
        i = add(node, "method" if parent else "function", node.name, sig, parent)
        scan(node, i)

    def fields(cls):
        out = [s.target.id for s in cls.body if isinstance(s, ast.AnnAssign) and isinstance(s.target, ast.Name)]
        for f in cls.body:
            if isinstance(f, ast.FunctionDef) and f.name == "__init__":
                for s in ast.walk(f):
                    for t in s.targets if isinstance(s, ast.Assign) else [s.target] if isinstance(s, ast.AnnAssign) else []:
                        if isinstance(t, ast.Attribute) and isinstance(t.value, ast.Name) and t.value.id == "self" and t.attr not in out:
                            out.append(t.attr)
        return out

    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            function(node, None)
        elif isinstance(node, ast.ClassDef):
            bases = ", ".join(ast.unparse(b) for b in node.bases)
            fs = fields(node)
            i = add(node, "class", node.name, f"class {node.name}{f'({bases})' if bases else ''}" + (f"  # fields: {', '.join(fs)}" if fs else ""), None, class_meta(node))
            for b in node.bases:
                for a in ast.walk(b):
                    if isinstance(a, ast.Name):
                        edge(i, "inherit", a.id, node.lineno)
            for s in node.body:
                if isinstance(s, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    function(s, i)
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            if isinstance(node, ast.Import):
                for a in node.names:
                    edge(0, "import", a.name, node.lineno)
            else:
                mod = "." * node.level + (node.module or "")
                edge(0, "import", mod, node.lineno)
                for a in node.names:
                    edge(0, "import", a.name, node.lineno, via=mod)
        else:
            target = node.targets[0] if isinstance(node, ast.Assign) and len(node.targets) == 1 else getattr(node, "target", None)
            if isinstance(node, (ast.Assign, ast.AnnAssign)) and isinstance(target, ast.Name) and target.id.isupper():
                seg = ast.get_source_segment(text, node) or ""
                add(node, "variable", target.id, seg if len(seg) <= VALUE_CAP else seg[:VALUE_CAP] + "…", None)
            scan(node, 0)
    return syms, list(edges.values())


def module_file(src: str, mod: str, paths) -> str | None:
    """The indexed file a module name refers to, seen from file `src` (relative `.x`, or absolute from the root or src's folder)."""
    level = len(mod) - len(mod.lstrip("."))
    parts = [p for p in mod[level:].split(".") if p]
    here = PurePosixPath(src).parent
    if level:
        for _ in range(level - 1):
            here = here.parent
    for base in [here] if level else [PurePosixPath("."), here]:
        p = base.joinpath(*parts)
        for c in (f"{p}.py" if parts else None, f"{p}/__init__.py"):
            c = str(PurePosixPath(c)) if c else None
            if c and c in paths:
                return c
    return None


def import_problem(src: str, mod: str, files) -> str | None:
    """Why `mod`, as written in project file `src` (leading dots = relative), cannot be imported; None when it can.
    `files` are the project's .py paths relative to its root, which is what sys.path is assumed to be."""
    level = len(mod) - len(mod.lstrip("."))
    parts = [p for p in mod[level:].split(".") if p]
    if level:
        return None if not parts or module_file(src, mod, files) else f"there is no module '{mod}' next to {src}"
    top = parts[0]
    if any(f == f"{top}.py" or f.startswith(f"{top}/") for f in files):  # a project module or package, found from the project root
        p = "/".join(parts)
        return None if f"{p}.py" in files or any(f.startswith(p + "/") for f in files) else f"there is no module '{mod}' in this project"
    if top in sys.stdlib_module_names or importlib.util.find_spec(top):
        return None
    near = sorted(f for f in files if f.rsplit("/", 1)[-1] == f"{top}.py")
    # an unknown name is probably a library the project has and Codeling's own environment lacks (pygame, numpy): only a project file of that name is evidence of a mistake
    return f"no module named '{mod}'; this project has {near[0]}, import it as `{near[0][:-3].replace('/', '.')}` (or relatively, `.{top}`)" if near else None


def _params(args: ast.arguments, drop_first=False) -> list:
    P = inspect.Parameter
    pos = args.posonlyargs + args.args
    defaults = [None] * (len(pos) - len(args.defaults)) + list(args.defaults)
    out = [P(a.arg, P.POSITIONAL_ONLY if i < len(args.posonlyargs) else P.POSITIONAL_OR_KEYWORD, default=... if d is not None else P.empty)
           for i, (a, d) in enumerate(zip(pos, defaults))]
    if args.vararg:
        out.append(P(args.vararg.arg, P.VAR_POSITIONAL))
    out += [P(a.arg, P.KEYWORD_ONLY, default=... if d is not None else P.empty) for a, d in zip(args.kwonlyargs, args.kw_defaults)]
    if args.kwarg:
        out.append(P(args.kwarg.arg, P.VAR_KEYWORD))
    return out[1:] if drop_first else out


def constructor_params(meta: dict, find_meta, depth=0):
    """The parameters `Class(...)` takes, or None when it cannot be known (a base class outside the project, several bases, ...)."""
    P = inspect.Parameter
    if depth > 8:
        return None
    if meta.get("init") is not None:
        return _params(ast.parse(f"def __init__({meta['init']}):\n    pass").body[0].args, drop_first=True)
    base = []
    bases = meta.get("bases", [])
    if len(bases) > 1:
        return None
    if bases:
        bm = find_meta(bases[0])
        base = None if bm is None else constructor_params(bm, find_meta, depth + 1)
        if base is None:
            return None
    if meta.get("dataclass"):
        fields = {p.name: p for p in base}
        for name, has_default in meta["own_fields"]:
            fields[name] = P(name, P.POSITIONAL_OR_KEYWORD, default=... if has_default else P.empty)
        return list(fields.values())
    return base


def import_name_problem(path: str, text: str, start: int, last: int, ix) -> str | None:
    """`from project_module import Name` on lines start..last where that module does not define or import `Name` (nor is it a submodule)."""
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return None
    paths = {r[0] for r in ix.db.execute("SELECT path FROM files")}
    for node in ast.walk(tree):
        if not (isinstance(node, ast.ImportFrom) and start <= node.lineno <= last):
            continue
        mod = "." * node.level + (node.module or "")
        target = module_file(path, mod, paths)
        if not target or target == path:
            continue
        have = {r[0] for r in ix.db.execute("SELECT s.name FROM symbols s JOIN files f ON f.id = s.file_id WHERE f.path = ? AND s.kind != 'module'", (target,))}
        have |= {r[0] for r in ix.db.execute("SELECT e.dst_name FROM edges e JOIN symbols s ON s.id = e.src_id JOIN files f ON f.id = s.file_id WHERE f.path = ? AND e.kind = 'import'", (target,))}
        if "*" in have:
            continue
        for a in node.names:
            if a.name != "*" and a.name not in have and not module_file(path, mod + ("." if not mod.endswith(".") else "") + a.name, paths):
                near = sorted(n for n in have if n[:1].isalpha())[:12]
                return f"`from {mod} import {a.name}` on line {node.lineno}: {target} has no `{a.name}`; it defines {', '.join(near) or 'nothing'}"
    return None


def class_members(ix, name: str, depth=0) -> set | None:
    """Names of the methods and fields of the project's class `name` (bases included), or None when that cannot be known."""
    rows = ix.rows("WHERE s.name = ? AND s.kind = 'class'", (name,))
    if len(rows) != 1 or depth > 6:
        return None
    meta = json.loads(rows[0]["meta"] or "{}")
    out = {r["name"] for r in ix.rows("WHERE s.parent_id = ?", (rows[0]["id"],))} | {f for f, _ in meta.get("own_fields", [])}
    out |= set(re.findall(r"self\.(\w+)", rows[0]["signature"] or "")) | set(re.findall(r"(\w+)", (rows[0]["signature"].split("# fields:")[1] if "# fields:" in rows[0]["signature"] else "")))
    for b in meta.get("bases", []):
        sub = class_members(ix, b, depth + 1)
        if sub is None:
            return None
        out |= sub
    return out


def bad_call(path: str, text: str, start: int, last: int, ix) -> str | None:
    """Why a call written on lines start..last of `text` cannot work: it names a function or class of this project and passes arguments
    that do not fit it. Calls the check cannot judge (unknown names, *args, shadowed names, attribute calls) are left alone."""
    try:
        tree = ast.parse(text)
        syms, _ = parse(text)
    except SyntaxError:
        return None
    local = {s["name"]: s for s in syms if s["parent"] in (None, 0) and s["kind"] in ("class", "function")}
    parent = {c: n for n in ast.walk(tree) for c in ast.iter_child_nodes(n)}

    def shadowed(node, name):  # a parameter or local variable of an enclosing function
        while node in parent:
            node = parent[node]
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
                a = node.args
                if name in [x.arg for x in a.posonlyargs + a.args + a.kwonlyargs] + [x.arg for x in (a.vararg, a.kwarg) if x]:
                    return True
                if isinstance(node, ast.Lambda):
                    continue
                if any(isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store) and n.id == name for n in ast.walk(node)):
                    return True
        return False

    def find(name):  # (kind, meta or signature text) of the one definition this name means, else None
        if name in local:
            s = local[name]
            return s["kind"], s["meta"] if s["kind"] == "class" else s["signature"]
        rows = [r for r in ix.rows("WHERE s.name = ? AND s.kind IN ('class', 'function')", (name,)) if r["path"] != path]
        if len(rows) != 1:
            return None
        r = rows[0]
        return r["kind"], json.loads(r["meta"] or "{}") if r["kind"] == "class" else r["signature"]

    def find_meta(name):
        found = find(name)
        return found[1] if found and found[0] == "class" else None

    imported = {(a.asname or a.name).split(".")[0] for n in ast.walk(tree) if isinstance(n, (ast.Import, ast.ImportFrom)) for a in n.names}
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and start <= node.lineno <= last:
            # `monster.health` / `monster.is_dead()` where `monster: Monster` is a parameter and the project's Monster has no such member
            fn = node
            while fn in parent and not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
                fn = parent[fn]
            a = next((x for x in (fn.args.args + fn.args.kwonlyargs) if x.arg == node.value.id), None) if isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)) else None
            cls = a.annotation.id if a is not None and isinstance(a.annotation, ast.Name) else None
            if cls and (members := class_members(ix, cls)) is not None and node.attr not in members and not node.attr.startswith("_"):
                return f"`{ast.unparse(node)}` on line {node.lineno}: {cls} has no `{node.attr}`; it has {', '.join(sorted(members)[:15])}"
        if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and start <= node.lineno <= last):
            continue
        name = node.func.id
        if any(isinstance(a, ast.Starred) for a in node.args) or any(k.arg is None for k in node.keywords) or shadowed(node, name):
            continue
        found = find(name)
        if not found:
            continue
        kind, what = found
        try:
            params = constructor_params(what, find_meta) if kind == "class" else _params(ast.parse(what + ":\n    pass").body[0].args)
            if params is None:
                continue
            inspect.Signature(params).bind(*[0] * len(node.args), **{k.arg: 0 for k in node.keywords})
        except TypeError as e:
            shown = ", ".join(f"{p.name}{'=...' if p.default is not inspect.Parameter.empty else ''}" for p in params)
            return f"`{ast.unparse(node)}` on line {node.lineno}: {e}; {name} takes ({shown})"
        except (ValueError, SyntaxError):
            continue
    return None


class Index:
    def __init__(self, db=":memory:"):
        self.db = sqlite3.connect(db, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA foreign_keys = ON")
        if not self.db.execute("SELECT 1 FROM sqlite_master WHERE name = 'files'").fetchone():
            self.db.executescript(SCHEMA)

    # ---- building ----

    def update(self, root) -> list[str]:
        """Re-parse files whose content changed, drop vanished ones. Returns the paths that were (re)parsed."""
        root = Path(root)
        disk = {str(p.relative_to(root)): p for p in sorted(root.rglob("*.py")) if not SKIP & set(p.relative_to(root).parts)}
        known = {r["path"]: r["hash"] for r in self.db.execute("SELECT path, hash FROM files")}
        changed, dirty = [], False
        for path in known.keys() - disk.keys():
            self.db.execute("DELETE FROM files WHERE path = ?", (path,))
            dirty = True
        for path, p in disk.items():
            try:
                text = p.read_text()
            except (OSError, UnicodeDecodeError):
                continue
            if known.get(path) == text_hash(text):
                continue
            try:
                syms, edges = parse(text)
            except (SyntaxError, ValueError):
                continue  # keep the old rows until the file parses again
            self.db.execute("DELETE FROM files WHERE path = ?", (path,))
            fid = self.db.execute("INSERT INTO files (path, hash, lang, size) VALUES (?, ?, 'python', ?)", (path, text_hash(text), len(text))).lastrowid
            ids = []
            for s in syms:
                ids.append(self.db.execute(
                    "INSERT INTO symbols (file_id, parent_id, name, kind, signature, start_line, end_line, body_hash, summary, meta) VALUES (?,?,?,?,?,?,?,?,?,?)",
                    (fid, ids[s["parent"]] if s["parent"] is not None else None, s["name"], s["kind"], s["signature"], s["start"], s["end"], s["body_hash"], s["summary"],
                     json.dumps(s["meta"]) if s.get("meta") else None)).lastrowid)
            self.db.executemany("INSERT INTO edges (src_id, dst_name, kind, via, line) VALUES (?,?,?,?,?)",
                                [(ids[e["src"]], e["dst_name"], e["kind"], e["via"], e["line"]) for e in edges])
            changed.append(path)
            dirty = True
        if dirty:
            self.resolve()  # shortcut: re-resolves every edge, fine for hundreds of files; do it per file when that gets slow
        self.db.commit()
        return changed

    def resolve(self):
        """Point each edge at the one symbol it names: same file first, then files the source imports, then a project-wide unique match."""
        paths = {r["id"]: r["path"] for r in self.db.execute("SELECT id, path FROM files")}
        by_path = {p: i for i, p in paths.items()}
        imports: dict[int, set[int]] = {}
        for e in self.db.execute("SELECT s.file_id, e.dst_name, e.via FROM edges e JOIN symbols s ON s.id = e.src_id WHERE e.kind = 'import'"):
            src = paths[e["file_id"]]
            mods = [e["dst_name"]] if e["via"] is None else [e["via"], e["via"] + ("" if e["via"].endswith(".") else ".") + e["dst_name"]]
            for m in mods:
                f = module_file(src, m, by_path)
                if f:
                    imports.setdefault(e["file_id"], set()).add(by_path[f])
        cands: dict[str, list] = {}
        for s in self.db.execute("SELECT id, file_id, name, kind FROM symbols WHERE kind != 'module'"):
            cands.setdefault(s["name"], []).append((s["id"], s["file_id"], s["kind"] == "method"))
        updates = []
        for e in self.db.execute("SELECT e.id, e.dst_name, e.kind, s.file_id FROM edges e JOIN symbols s ON s.id = e.src_id WHERE e.kind != 'import'"):
            want_method = e["kind"] == "method"
            pool = [c for c in cands.get(e["dst_name"], []) if c[2] == want_method]
            pick = None
            for group in ([c for c in pool if c[1] == e["file_id"]], [c for c in pool if c[1] in imports.get(e["file_id"], ())], pool):
                if len(group) == 1:
                    pick = group[0][0]
                    break
                if group:
                    break  # several candidates at the nearest level: ambiguous, do not guess
            updates.append((pick, e["id"]))
        self.db.executemany("UPDATE edges SET dst_id = ? WHERE id = ?", updates)

    # ---- queries ----

    SELECT = "SELECT s.id, f.path, s.name, s.kind, s.signature, s.summary, s.start_line AS start, s.end_line AS end, s.parent_id, s.meta FROM symbols s JOIN files f ON f.id = s.file_id"

    def rows(self, where="", args=()):
        return [dict(r) for r in self.db.execute(f"{self.SELECT} {where}", args)]

    def outline(self, path):
        return self.rows("WHERE f.path = ? AND s.kind != 'module' ORDER BY s.start_line", (path,))

    def find(self, path, name):
        found = self.rows("WHERE f.path = ? AND s.name = ? AND s.kind != 'module' ORDER BY s.start_line", (path, name))
        return found[0] if found else None

    def import_line(self, name, path):
        """`from pkg.mod import name` when exactly one other file of the project defines `name` at the top level, else None."""
        found = [r for r in self.rows("WHERE s.name = ? AND s.kind IN ('class', 'function', 'variable') AND (s.parent_id IS NULL OR s.parent_id IN (SELECT id FROM symbols WHERE kind = 'module'))", (name,)) if r["path"] != path]
        if len(found) != 1:
            return None
        mod = found[0]["path"][:-3].replace("/", ".").removesuffix(".__init__")
        return f"from {mod} import {name}"

    def neighbours(self, sym_id):
        """One hop: symbols this one refers to, and symbols that refer to it (import lines don't count)."""
        out = self.rows("WHERE s.id IN (SELECT dst_id FROM edges WHERE src_id = ? AND dst_id IS NOT NULL AND kind != 'import' AND dst_id != ?) ORDER BY f.path, s.start_line", (sym_id, sym_id))
        into = self.rows("WHERE s.id IN (SELECT src_id FROM edges WHERE dst_id = ? AND kind != 'import' AND src_id != ?) ORDER BY f.path, s.start_line", (sym_id, sym_id))
        return {"callees": out, "callers": into}

    def search(self, text, limit=8):
        """Symbols whose name, signature or summary share words with `text`, best first."""
        words = [w for w in re.findall(r"\w+", text.lower()) if w not in STOP]
        scored = []
        for r in self.rows("WHERE s.kind != 'module'"):
            name, rest = r["name"].lower(), f"{r['signature']} {r['summary']}".lower()
            parts = set(re.findall(r"[a-z0-9]+", name))
            score = sum(3 if w in parts else 2 if w in name else 1 if w in rest else 0 for w in words)
            if score:
                scored.append((-score, r["path"], r["start"], r))
        return [t[3] for t in sorted(scored, key=lambda t: t[:3])[:limit]]

    def repo_map(self, budget=2000, focus=(), skip=()):
        """Top-level signatures per file (methods under their class), `focus` files first, cut at a line boundary within `budget`."""
        files = sorted((r["path"] for r in self.db.execute("SELECT path FROM files")), key=lambda p: (p not in focus, p))
        out, size = [], 0
        for path in files:
            if path in skip:
                continue
            body = [f"{'    ' if r['parent_id'] else '  '}{r['signature'].splitlines()[0][:100]}" for r in self.outline(path)]
            for line in ([path] + body) if body else []:
                if size + len(line) + 1 > budget:
                    return "\n".join(out)
                out.append(line)
                size += len(line) + 1
        return "\n".join(out)

    def context_for(self, path, buffer, start, end, prompt="", budget=6000):
        """The read-only block a small model gets with an edit: the file (from the editor buffer), what the selected lines use,
        the modules the file imports, who calls the enclosing symbol, prompt matches, then a project map. Never the selected lines."""
        try:
            syms, edges = parse(buffer)
        except SyntaxError:
            syms, edges = [], []  # unsaved code that does not parse yet: the rest of the index still works
        lines = buffer.splitlines()
        locked = "\n".join(lines[start - 1 : end])
        seen = set()
        shown = lambda r: f"{r['path']}:{r['start']}  {r['signature']}" + (f"  - {r['summary']}" if r["summary"] else "")

        first = min([s["start"] for s in syms if s["kind"] != "module" and s["parent"] in (None, 0)] or [len(lines) + 1])
        header = [f"{i}: {lines[i - 1]}" for i in range(1, first) if lines[i - 1].strip() and not lines[i - 1].startswith("@") and not start <= i <= end][:12]
        here = [f"{s['start']}: {s['signature']}" for s in syms if s["kind"] != "module" and not start <= s["start"] <= end][:20]

        names = set(re.findall(r"[A-Za-z_]\w*", locked))
        attrs = set(re.findall(r"\.\s*([A-Za-z_]\w*)", locked))
        used = []
        for r in self.rows("WHERE f.path != ? AND s.kind != 'module' ORDER BY f.path, s.start_line", (path,)):
            if r["name"] in (attrs if r["kind"] == "method" else names):
                used.append(r)
        used_lines = []
        for r in used[:8]:
            used_lines.append(shown(r))
            if r["kind"] == "class":
                used_lines += [f"    {m['signature']}" for m in self.rows("WHERE s.parent_id = ? ORDER BY s.start_line", (r["id"],))[:8]]

        known = {r["path"] for r in self.db.execute("SELECT path FROM files")}
        imported = []
        for e in edges:
            if e["kind"] == "import":
                for m in [e["dst_name"]] if e["via"] is None else [e["via"], e["via"] + ("" if e["via"].endswith(".") else ".") + e["dst_name"]]:
                    f = module_file(path, m, known)
                    if f and f != path and f not in imported:
                        imported.append(f)
        api = [f"{r['path']}:{r['start']}  {r['signature']}" for f in imported for r in self.outline(f) if r["parent_id"] is None]

        enclosing = min((s for s in syms if s["kind"] in ("function", "method") and s["start"] <= start and s["end"] >= end), key=lambda s: s["end"] - s["start"], default=None)
        callers = []
        if enclosing and (me := self.find(path, enclosing["name"])):
            callers = [f"{r['path']}:{r['start']}  {r['signature']}" for r in self.neighbours(me["id"])["callers"][:5]]

        hits = [shown(r) for r in self.search(prompt) if r["path"] != path] if prompt else []
        sections = [("This file (read-only)", header + here), ("Used by the selected lines", used_lines), ("Modules this file imports", api),
                    (f"Callers of {enclosing['name']}" if enclosing else "Callers", callers), ("Matches for your request", hits)]
        sections.append(("Rest of the project", self.repo_map(budget, skip={path, *imported}).splitlines()))

        out = "Context from the rest of the project, read-only (you cannot change these lines; do not repeat them in an edit):\n"
        size = len(out) + 2
        for title, rows in sections:
            rows = [r for r in rows if not (r in seen or seen.add(r))]
            if not rows:
                continue
            if size + len(title) + 2 + len(rows[0]) + 1 > budget:
                break
            out += f"\n{title}:\n"
            size += len(title) + 3
            for r in rows:
                if size + len(r) + 1 > budget:
                    return out + "\n"[: max(0, budget - size)]
                out += r + "\n"
                size += len(r) + 1
        return out + "\n" if out.count("\n") > 1 else ""


def main():
    ap = argparse.ArgumentParser(prog="python -m codeling.index", description="Index a project and query it.")
    ap.add_argument("root")
    ap.add_argument("--update", action="store_true", help="(always done first) re-parse changed files")
    ap.add_argument("--outline", metavar="PATH")
    ap.add_argument("--search", metavar="QUERY")
    ap.add_argument("--context", nargs=3, metavar=("PATH", "START", "END"))
    ap.add_argument("--prompt", default="", help="request words for --context")
    a = ap.parse_args()
    ix = Index()
    ix.update(a.root)
    if a.outline:
        print("\n".join(f"{r['path']}:{r['start']}-{r['end']}  {r['signature']}" for r in ix.outline(a.outline)))
    if a.search:
        print("\n".join(f"{r['path']}:{r['start']}-{r['end']}  {r['signature']}" for r in ix.search(a.search)))
    if a.context:
        path, s, e = a.context[0], int(a.context[1]), int(a.context[2])
        print(ix.context_for(path, (Path(a.root) / path).read_text(), s, e, a.prompt))
    if not (a.outline or a.search or a.context):
        n = ix.db.execute("SELECT count(*) FROM files").fetchone()[0], ix.db.execute("SELECT count(*) FROM symbols").fetchone()[0]
        print(f"{n[0]} files, {n[1]} symbols")


if __name__ == "__main__":
    main()
