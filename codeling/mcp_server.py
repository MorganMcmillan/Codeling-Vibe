"""MCP tool server. Read tools + edit_range (proposal only). No shell, no writes. Usage: mcp_server.py ROOT AUDIT_FILE"""
import ast
import json
import shutil
import sys
import time
from pathlib import Path

from mcp.server.mcpserver import MCPServer
from ripgrepy import Ripgrepy

from codeling.index import Index, bad_call, import_name_problem, import_problem
from codeling.locks import Lock, Rejection, as_dict, edit_range as _locks_edit_range, text_hash

ROOT = Path(sys.argv[1] if len(sys.argv) > 1 else ".").resolve()
AUDIT = Path(sys.argv[2]) if len(sys.argv) > 2 else ROOT / ".codeling-audit.jsonl"
CAP = 2000  # chars per tool result
PER_FILE = 5  # grep hits shown per file
SKIP = {".git", ".venv", "__pycache__", "node_modules"}
mcp = MCPServer("codeling")


def audited(fn):
    def wrap(*a, **kw):
        out, outcome = None, "ok"
        try:
            out = fn(*a, **kw)
        except Rejection as e:
            out, outcome = json.dumps({"rejected": e.code, "detail": e.detail} | ({"draft": as_dict(e.draft)} if e.draft else {})), f"rejected:{e.code}"
        except Exception as e:  # tool errors go back to the model, not up the stack
            out, outcome = json.dumps({"error": str(e)}), "error"
        with AUDIT.open("a") as f:  # note: the args exclude `text`, so whole files are never logged
            f.write(json.dumps({"ts": time.strftime("%H:%M:%S"), "tool": fn.__name__, "args": {k: v for k, v in kw.items() if k != "text"} or list(a), "bytes": len(out), "outcome": outcome}) + "\n")
        return out
    wrap.__name__, wrap.__doc__ = fn.__name__, fn.__doc__
    wrap.__wrapped__ = fn  # keep signature for FastMCP schema
    return wrap


SCOPE = ("*.py", "*.md", "docs/*")  # the files an edit may touch; keep in step with daemon.SCOPE


def safe(rel: str) -> Path:
    p = (ROOT / rel).resolve()
    if not p.is_relative_to(ROOT):
        raise Rejection("not_allowed_path", rel)
    return p


def py_files():
    return sorted(p for p in ROOT.rglob("*.py") if not SKIP & set(p.relative_to(ROOT).parts))


def source(path: str, text: str = "") -> str:
    """The text a tool works on: the editor buffer when the app sends one (tweak views, unsaved edits), else the file on disk."""
    p = safe(path)
    return text if text else p.read_text()


def capped(s: str, cursor: int = 0) -> str:
    chunk = s[cursor : cursor + CAP]
    nxt = cursor + CAP
    return json.dumps({"text": chunk, "next_cursor": nxt if nxt < len(s) else None})


def symbols(p: Path):
    for n in ast.walk(ast.parse(p.read_text())):
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            args = f"({ast.unparse(n.args)})" if not isinstance(n, ast.ClassDef) else ""
            yield f"{p.relative_to(ROOT)}:{n.lineno}-{n.end_lineno} {n.name}{args}"


def tool(fn):
    w = audited(fn)
    mcp.tool()(w)
    return w


INDEX = Index()


def _edit_range(path, *args, **kw):
    """edit_range plus the import and call checks against this project's files and index."""
    files = {str(p.relative_to(ROOT)) for p in py_files()}
    INDEX.update(ROOT)  # incremental: only changed files are parsed
    return _locks_edit_range(path, *args, import_check=lambda mod: import_problem(path, mod, files),
                             defined_in=lambda name: INDEX.import_line(name, path),
                             call_check=lambda text, a, b: import_name_problem(path, text, a, b, INDEX) or bad_call(path, text, a, b, INDEX), **kw)


@tool
def find_files(pattern: str = "*.py") -> str:
    """List files in the project matching a glob such as *.py."""
    return capped("\n".join(str(p.relative_to(ROOT)) for p in ROOT.rglob(pattern) if p.is_file() and not SKIP & set(p.relative_to(ROOT).parts)))


@tool
def get_outline(path: str, cursor: int = 0) -> str:
    """Signatures and line spans (path:start-end name(args)) of every function/class in a Python file. Use this before reading code."""
    return capped("\n".join(symbols(safe(path))), cursor)


@tool
def search_symbols(query: str) -> str:
    """Find functions/classes whose name contains the query, across the project."""
    return capped("\n".join(s for p in py_files() for s in symbols(p) if query.lower() in s.split(" ", 1)[1].lower()))


@tool
def read_range(path: str, start: int, end: int, text: str = "") -> str:
    """Read lines start..end (1-based, inclusive) of a file, with line numbers and the file's base_hash."""
    text = source(path, text)
    ls = text.splitlines()
    body = "\n".join(f"{i}: {ls[i-1]}" for i in range(max(1, start), min(end, len(ls)) + 1))
    return capped(f"base_hash={text_hash(text)}\n{body}")


@tool
def grep(pattern: str, path: str = ".", cursor: int = 0) -> str:
    """Regex search in the project's text files (ripgrep, skips what .gitignore lists); returns path:line: text. Leave cursor at 0 unless a result gave a next_cursor (a character offset, not a line number)."""
    if not shutil.which("rg"):
        return capped("grep needs ripgrep (rg) installed")
    rg = Ripgrepy(pattern, str(safe(path))).json().auto_hybrid_regex().max_filesize("1M").max_columns(300)  # hybrid: lookarounds and backreferences fall back to PCRE2; the size and width caps keep minified or generated files out
    for skip in sorted(SKIP):
        rg = rg.glob(f"!{skip}")
    try:
        found = rg.run().as_dict
    except (RuntimeError, ValueError):  # a regex rg cannot parse leaves it no output to decode
        return capped(f"grep failed: ripgrep could not run the pattern {pattern!r}; check the regex")
    hits = sorted((Path(m["data"]["path"]["text"]).relative_to(ROOT), m["data"]["line_number"], m["data"]["lines"]["text"].strip()) for m in found if m["type"] == "match")
    defs = {}  # file -> (start, end, name) of every function/class, so a hit can say which one it is in

    def inside(p, n):
        if p not in defs:
            if p.suffix != ".py":  # only Python has functions and decorators we can name
                defs[p] = []
                return ""
            try:
                defs[p] = [(d.lineno, d.end_lineno, d.name) for d in ast.walk(ast.parse((ROOT / p).read_text())) if isinstance(d, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))]
            except (SyntaxError, UnicodeDecodeError):
                defs[p] = []
        if (ROOT / p).read_text().splitlines()[n - 1].lstrip().startswith("@") and (after := [d for d in defs[p] if n < d[0] <= n + 6]):  # a decorator line: say what it decorates
            return f"  [decorates {min(after)[2]}]"
        within = [d for d in defs[p] if d[0] < n <= d[1]]  # d[0] < n: the def line itself already names it
        return f"  [in {min(within, key=lambda d: d[1] - d[0])[2]}]" if within else ""
    lines, per_file, files = [], {}, len({p for p, _, _ in hits})
    for p, n, t in hits:
        per_file[p] = per_file.get(p, 0) + 1
        if per_file[p] <= PER_FILE:  # one noisy file must not use up the whole result
            lines.append(f"{p}:{n}: {t}{inside(p, n)}")
        elif per_file[p] == PER_FILE + 1:
            lines.append(f"{p}: ... more matches in this file")
    out = "\n".join(lines)
    if len(out) > CAP:  # an overflowing result opens with its size, so the model narrows the search (on every page, so cursor offsets stay consistent)
        out = f"{len(hits)} matches in {files} files; only the first are shown. Search a more specific pattern or one folder to see the rest.\n" + out
    return capped(out, cursor)


@tool
def edit_range(path: str, start: int, end: int, new_text: str, base_hash: str = "", mode: str = "strict", lock_start: int = 0, lock_end: int = 0, text: str = "") -> str:
    """Propose replacing lines start..end with new_text. Writes nothing; the user approves. base_hash, mode, lock_* and text are filled in by the app."""
    lock = Lock(lock_start, lock_end, mode) if lock_start else None
    prop = _edit_range(path, source(path, text), start, end, new_text, base_hash, mode, lock, SCOPE)
    return json.dumps({"proposal": as_dict(prop)})


@tool
def insert_after(path: str, inserts: list[dict], base_hash: str = "", mode: str = "strict", lock_start: int = 0, lock_end: int = 0, text: str = "") -> str:
    """Insert new lines after existing lines. inserts is a list of {"after_text": one existing line copied exactly, "new_text": the new line(s)}; one item per place to insert. Indentation is fixed up automatically. Writes nothing; the user approves."""
    import textwrap
    text = source(path, text)
    ls = text.splitlines()
    lo, hi = (lock_start, lock_end) if lock_start else (1, len(ls))  # search only inside the lock
    if not inserts:
        raise Rejection("bad_range", "inserts is empty")
    if all(not ls[i - 1].strip() for i in range(lo, min(hi, len(ls)) + 1)):  # an empty file, or only blank lines locked: nothing to anchor on, so the text goes there
        new = "\n".join(textwrap.dedent(str(it.get("new_text", ""))).strip("\n") for it in inserts) + "\n"
        lock = Lock(lock_start, lock_end, mode) if lock_start else None
        prop = _edit_range(path, text, lo, max(lo, min(hi, len(ls))), new, base_hash, mode, lock, SCOPE)
        return json.dumps({"proposal": as_dict(prop)})
    add: dict[int, str] = {}
    for it in inserts:
        after = str(it.get("after_text", ""))
        hits = [i for i in range(lo, min(hi, len(ls)) + 1) if ls[i - 1].strip() == after.strip()]
        if len(hits) != 1:
            raise Rejection("bad_range", f"after_text {after!r} matched {len(hits)} lines in {lo}-{hi}; copy one line of the code exactly")
        line = hits[0]
        ref = ls[line] if ls[line - 1].rstrip().endswith(":") and line < len(ls) else ls[line - 1]  # block opener: indent like the body
        indent = ref[: len(ref) - len(ref.lstrip())]
        add[line] = add.get(line, "") + textwrap.indent(textwrap.dedent(str(it.get("new_text", ""))).strip("\n"), indent) + "\n"
    first, last = min(add), max(add)  # one proposal covering every insertion point
    new_text = "".join(ls[i - 1] + "\n" + add.get(i, "") for i in range(first, last + 1))
    lock = Lock(lock_start, lock_end, mode) if lock_start else None
    prop = _edit_range(path, text, first, last, new_text, base_hash, mode, lock, SCOPE)
    return json.dumps({"proposal": as_dict(prop)})


@tool
def insert_at_top(path: str, new_text: str, base_hash: str = "", mode: str = "strict", lock_start: int = 0, lock_end: int = 0, text: str = "") -> str:
    """Insert new_text as the first statement(s) of the locked function or block (right after its def line). Indentation is automatic. Writes nothing; the user approves."""
    if not lock_start:
        raise Rejection("bad_range", "insert_at_top needs a locked range")
    ls = source(path, text).splitlines()
    head = next((i for i in range(lock_start, min(lock_end, len(ls)) + 1) if ls[i - 1].rstrip().endswith(":")), None)
    if head is None:
        raise Rejection("bad_range", "no block opener (line ending in ':') in the locked range")
    return insert_after.__wrapped__(path, [{"after_text": ls[head - 1], "new_text": new_text}], base_hash, mode, lock_start, head, text)  # search only the opener line


@tool
def delete_lines(path: str, first_text: str, last_text: str = "", base_hash: str = "", mode: str = "strict", lock_start: int = 0, lock_end: int = 0, text: str = "") -> str:
    """Delete the line whose text is first_text, or the span from first_text through last_text (copy each line exactly from the code). Writes nothing; the user approves."""
    text = source(path, text)
    ls = text.splitlines()
    lo, hi = (lock_start, lock_end) if lock_start else (1, len(ls))  # search only inside the lock
    match = lambda t, a: [i for i in range(a, min(hi, len(ls)) + 1) if ls[i - 1].strip() == t.strip()]
    hits = match(first_text, lo)
    if len(hits) != 1:
        raise Rejection("bad_range", f"first_text matched {len(hits)} lines in {lo}-{hi}; copy one line of the code exactly")
    first = hits[0]
    ends = match(last_text, first) if last_text else [first]
    if not ends:
        raise Rejection("bad_range", "last_text not found after first_text")
    lock = Lock(lock_start, lock_end, mode) if lock_start else None
    prop = _edit_range(path, text, first, ends[0], "", base_hash, mode, lock, SCOPE, warn_shrink=False)  # deleting is what was asked for
    return json.dumps({"proposal": as_dict(prop)})


if __name__ == "__main__":
    mcp.run()
