"""Pure edit_range: lock modes, stale check, scope, syntax check. No MCP, no model, no I/O."""
import ast
import builtins
import difflib
import re
import symtable
import hashlib
from dataclasses import asdict, dataclass, replace
from fnmatch import fnmatch


class Rejection(Exception):
    def __init__(self, code: str, detail: str, draft=None):
        super().__init__(f"{code}: {detail}")
        self.code, self.detail = code, detail
        self.draft = draft  # for syntax_error: the Proposal that was refused, so it can be shown to the user as malformed


@dataclass(frozen=True)
class Lock:
    start: int  # 1-based, inclusive
    end: int
    mode: str  # "strict" | "highlight"


@dataclass(frozen=True)
class Proposal:
    path: str
    base_hash: str
    start: int
    end: int
    new_text: str
    diff: str
    summary: str
    flagged: bool  # highlight-mode edit that left the hinted range
    new_lock: Lock | None
    malformed: str = ""  # non-empty: the syntax error; such a proposal can be tweaked but never applied as is
    shrinks: bool = False  # replacement removes most of the replaced lines; the user probably wanted an insert


def text_hash(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()[:12]


def _lines(text: str) -> list[str]:
    return text.splitlines(True)


def _with_newline(text: str) -> list[str]:
    ls = _lines(text)
    if ls and not ls[-1].endswith("\n"):
        ls[-1] += "\n"
    return ls


def apply_lines(text: str, start: int, end: int, new_text: str) -> str:
    ls = _lines(text)
    if ls and not ls[-1].endswith("\n"):
        ls[-1] += "\n"
    ls[start - 1 : end] = _with_newline(new_text)
    return "".join(ls)


def _indent(line: str) -> int | None:
    return None if not line.strip() else len(line) - len(line.lstrip(" "))


def fit_indent(path: str, text: str, start: int, end: int, new_text: str) -> tuple[str, int]:
    """A model is bad at indentation, so shift the whole edit until its first line sits at the same indentation as the first
    non-blank line it replaces. If that gives valid Python it wins; else the text as written is tried; else the shifted one is
    returned (the more likely intent). Returns (text, spaces shifted). shortcut: spaces only (tabs: left alone), Python only."""
    if not path.endswith(".py") or "\t" in new_text:
        return new_text, 0
    want = next((i for i in map(_indent, _lines(text)[start - 1 : end]) if i is not None), None)
    got = next((i for i in map(_indent, new_text.split("\n")) if i is not None), None)
    if want is None or got is None or want == got:
        return new_text, 0
    d = want - got
    fix = lambda s: s if not s.strip() else " " * d + s if d > 0 else s[-d:] if s[:-d].strip() == "" else s  # a line less indented than d is left alone
    shifted = "\n".join(map(fix, new_text.split("\n")))

    def valid(t):
        try:
            compile(apply_lines(text, start, end, t), path, "exec")
            return True
        except SyntaxError:
            return False

    if valid(shifted):
        return shifted, d
    return (new_text, 0) if valid(new_text) else (shifted, d)


def shift_lock(lock: Lock, start: int, end: int, delta: int) -> Lock:
    """Keep the lock covering the same code after an edit of [start,end] changed the line count by delta."""
    if end < lock.start:  # edit entirely above the lock
        return replace(lock, start=lock.start + delta, end=lock.end + delta)
    if start > lock.end:  # entirely below
        return lock
    return replace(lock, end=max(lock.start, lock.end + delta))  # inside or overlapping


def undefined_at_import(text: str) -> list[tuple[int, str]]:
    """(line, name) for names that module-level code reads while the module is being imported (decorators, base classes, default values,
    top-level statements) before anything defines them. Function bodies and annotations are lazy, so they are not looked at.
    Returns [] when it cannot tell (syntax error, `import *`)."""
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return []
    if any(isinstance(n, ast.ImportFrom) and any(a.name == "*" for a in n.names) for n in ast.walk(tree)):
        return []

    def binds(node):  # every name this statement (and what is nested in it) defines
        out = set()
        for n in ast.walk(node):
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                out.add(n.name)
            elif isinstance(n, ast.Name) and isinstance(n.ctx, (ast.Store, ast.Del)):
                out.add(n.id)
            elif isinstance(n, (ast.Import, ast.ImportFrom)):
                out |= {(a.asname or a.name).split(".")[0] for a in n.names}
            elif isinstance(n, ast.ExceptHandler) and n.name:
                out.add(n.name)
            elif isinstance(n, ast.arg):
                out.add(n.arg)
        return out

    def reads(node):  # names evaluated at import time
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            args = node.args
            for sub in list(getattr(node, "decorator_list", [])) + args.defaults + [d for d in args.kw_defaults if d]:
                yield from reads(sub)
            return
        if isinstance(node, ast.ClassDef):
            for sub in node.decorator_list + node.bases + [k.value for k in node.keywords]:
                yield from reads(sub)
            return  # the body is checked separately, with the class's own names in scope
        if isinstance(node, ast.arg):
            return
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
            yield node.lineno, node.id
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.AnnAssign,)):
                yield from reads(child.value) if child.value else ()
            else:
                yield from reads(child)

    def walk(body, defined):
        problems = []
        for stmt in body:
            inner = defined | binds(stmt) if isinstance(stmt, (ast.If, ast.For, ast.While, ast.With, ast.Try)) else defined
            inner = inner | {n.id for c in ast.walk(stmt) if isinstance(c, ast.comprehension) for n in ast.walk(c.target) if isinstance(n, ast.Name)} \
                          | {a.arg for c in ast.walk(stmt) if isinstance(c, ast.Lambda) for a in c.args.args}  # a comprehension's or lambda's own variables
            if isinstance(stmt, ast.AnnAssign):
                found = list(reads(stmt.value)) if stmt.value else []
            elif isinstance(stmt, ast.ClassDef):
                found = list(reads(stmt))
                problems += walk(stmt.body, defined | {stmt.name})
            else:
                found = list(reads(stmt))
            problems += [(ln, n) for ln, n in found if n not in inner and n not in dir(builtins) and n not in ("__name__", "__file__", "__doc__")]
            defined = defined | binds(stmt)
        return problems

    return sorted(set(walk(tree.body, set())))


def undefined_in_functions(text: str) -> list[tuple[int, str, str]]:
    """(def line, function name, name) for names a function reads that its own scopes, the module and the builtins do not define.
    Class attributes are not visible from methods, and `import *` makes it impossible to tell, so then it returns []."""
    try:
        tree = ast.parse(text)
        table = symtable.symtable(text, "<file>", "exec")
    except (SyntaxError, ValueError):
        return []
    if any(isinstance(n, ast.ImportFrom) and any(a.name == "*" for a in n.names) for n in ast.walk(tree)):
        return []
    module = {s.get_name() for s in table.get_symbols() if s.is_assigned() or s.is_imported() or s.is_namespace()}
    ok = module | set(dir(builtins)) | {"__name__", "__file__", "__doc__", "__class__"}
    found = []

    def visit(t):
        for child in t.get_children():
            if child.get_type() == "function":
                for sym in child.get_symbols():
                    if sym.is_global() and sym.is_referenced() and sym.get_name() not in ok:
                        found.append((child.get_lineno(), child.get_name(), sym.get_name()))
            visit(child)

    visit(table)
    return sorted(set(found))


IMPORT = re.compile(r"^[ \t]*(?:import[ \t]+([\w., \t]+?)|from[ \t]+(\.*[\w.]*)[ \t]+import[ \t]+[^#\n]*)[ \t]*(?:#.*)?$", re.M)
DEFINES = re.compile(r"\s*(async\s+def|def|class)\s|\s*@")


def edit_range(path, text, start, end, new_text, base_hash, mode="strict", lock=None, scope=("*",), warn_shrink=True, import_check=None, call_check=None, defined_in=None) -> Proposal:
    if ".." in path.split("/") or path.startswith("/") or not any(fnmatch(path, g) for g in scope):
        raise Rejection("not_allowed_path", path)
    if base_hash != text_hash(text):
        raise Rejection("stale", "file changed since it was read; re-read and retry")
    n = max(1, len(_lines(text)))  # an empty file still has a line 1 to write into
    if not (1 <= start <= end <= n):
        raise Rejection("bad_range", f"{start}-{end} outside 1-{n}")
    flagged = False
    if lock is not None:
        if not (lock.start <= start and end <= lock.end):
            if mode == "strict":
                raise Rejection("out_of_lock", f"{start}-{end} not inside locked {lock.start}-{lock.end}")
            flagged = True
    if path.endswith(".py"):
        first_old = next((l for l in _lines(text)[start - 1 : end] if l.strip()), "")
        first_new = next((l for l in _lines(new_text) if l.strip() and not l.lstrip().startswith(("import ", "from ", "#"))), "")
        deeper = len(first_new) - len(first_new.lstrip()) > len(first_old) - len(first_old.lstrip())
        if DEFINES.match(first_old) and first_new and not DEFINES.match(first_new) and deeper:  # body only: the lines would join the function above
            raise Rejection("lost_definition", f"the selected lines start with `{first_old.strip()}`; your edit must start with a def/class line too: write the whole function, signature included")
    if path.endswith(".py") and import_check:  # lint-and-retry: an import that cannot work is sent back with the reason
        for m in IMPORT.finditer(new_text):
            for mod in [m.group(2)] if m.group(2) else [x.split(" as ")[0].strip() for x in m.group(1).split(",")]:
                if problem := import_check(mod):
                    raise Rejection("bad_import", f"`{m.group(0).strip()}`: {problem}")
    new_text, shifted = fit_indent(path, text, start, end, new_text)
    if path.endswith(".py"):  # a small model re-adds the imports it knows it needs; they already exist (or belong outside the lock)
        old = _lines(text)
        outside = {s.rstrip(): i + 1 for i, s in enumerate(old) if not start <= i + 1 <= end}
        for s in _lines(new_text):
            if s.startswith(("import ", "from ")) and s.rstrip() in outside:
                raise Rejection("duplicate_import", f"'{s.strip()}' is already at line {outside[s.rstrip()]}; remove that line from new_text")
    result = apply_lines(text, start, end, new_text)
    err = ""
    if path.endswith(".py"):
        try:
            compile(result, path, "exec")  # also catches e.g. 'return' outside a function
        except SyntaxError as e:
            err = f"line {e.lineno}: {e.msg}"
    if not err and path.endswith(".py"):  # only names on the lines this edit wrote: an old problem elsewhere must not block it
        last = start + len(_with_newline(new_text)) - 1
        mine = [(ln, nm) for ln, nm in undefined_at_import(result) if start <= ln <= last]
        spans = {}  # def line -> last line, so an edit anywhere inside a function counts as an edit of that function
        for n in ast.walk(ast.parse(result)):
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
                spans[n.lineno] = max(spans.get(n.lineno, 0), n.end_lineno)
        for ln, fn, nm in undefined_in_functions(result):
            if ln <= last and spans.get(ln, ln) >= start and not mine:
                fix = defined_in(nm) if defined_in else None  # the index knows which file defines it
                raise Rejection("undefined_name", f"`{nm}` is used in `{fn}` but is never defined or imported in this file" + (f"; add the line `{fix}`" if fix else " (add the import, or define it)"))
        if not mine and call_check and (problem := call_check(result, start, last)):  # a call to a project function/class that cannot bind
            raise Rejection("bad_call", problem)
        if mine:
            raise Rejection("undefined_name", f"line {mine[0][0]}: `{mine[0][1]}` is used when the module loads but is never defined or imported in this file" + (" (add the import line)" if mine[0][1][0].isalpha() else ""))
    diff = "".join(difflib.unified_diff(_lines(text), _lines(result), f"a/{path}", f"b/{path}"))
    delta = len(_with_newline(new_text)) - (end - start + 1)
    new_lock = shift_lock(lock, start, end, delta) if lock else None
    summary = f"{path}:{start}-{end} -> {len(_with_newline(new_text))} line(s)" + (" [OUTSIDE HINT]" if flagged else "") + (f" [re-indented {shifted:+d}]" if shifted else "")
    old_n, new_n = end - start + 1, len(_with_newline(new_text))
    shrinks = warn_shrink and old_n >= 3 and new_n * 2 < old_n
    prop = Proposal(path, base_hash, start, end, new_text, diff, summary, flagged, new_lock, err, shrinks)
    if err:
        raise Rejection("syntax_error", err, prop)
    return prop


def as_dict(p: Proposal) -> dict:
    return asdict(p)
