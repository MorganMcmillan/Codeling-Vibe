"""Steps of an agentic run: the planner says where each edit goes (a file, an anchor, an edit kind, a task); this module checks the steps
and turns an anchor into lines. Anchors are names or exact lines, never line numbers, so they still find their place after earlier steps
have moved the code. Pure: no I/O."""
import ast
import json
import re
from pathlib import PurePosixPath

EDITS = ("replace", "insert", "delete", "create")


def span(text, path, symbol=None, line=None):
    """(start, end), 1-based and inclusive, of the anchor in text, or a problem string. symbol: a function or class (Class.method allowed,
    decorators included) or a module-level constant (NAME = ...), Python only; line: an existing line, compared without surrounding spaces, that must occur exactly once."""
    if symbol:
        if not str(path).endswith(".py"):
            return f"symbol {symbol!r} given for {path}, which is not a Python file: use line"
        try:
            tree = ast.parse(text)
        except SyntaxError as e:
            return f"{path} does not parse (line {e.lineno}), so {symbol!r} cannot be found"
        hits, names = [], []

        def walk(node, prefix):
            for n in ast.iter_child_nodes(node):
                if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                    names.append(prefix + n.name)
                    if symbol in (n.name, prefix + n.name):
                        hits.append((min([n.lineno] + [d.lineno for d in n.decorator_list]), n.end_lineno))
                    walk(n, prefix + n.name + ".")
                elif not prefix and isinstance(n, (ast.Assign, ast.AnnAssign)):  # a module-level constant such as DB = "x.json"
                    for t in n.targets if isinstance(n, ast.Assign) else [n.target]:
                        if isinstance(t, ast.Name):
                            names.append(t.id)
                            if t.id == symbol:
                                hits.append((n.lineno, n.end_lineno))

        walk(tree, "")
        if len(hits) == 1:
            return hits[0]
        return f"symbol {symbol!r} not found in {path}; it has: {', '.join(names[:20]) or 'nothing'}" if not hits else f"symbol {symbol!r} is defined {len(hits)} times in {path}: use Class.name"
    if line is not None:
        rows = [i for i, l in enumerate(text.splitlines(), 1) if l.strip() == line.strip()]
        if len(rows) == 1:
            return rows[0], rows[0]
        return f"line {line!r} not found in {path}" if not rows else f"line {line!r} appears {len(rows)} times in {path}: use a symbol or a more exact line"
    return "no anchor: give symbol or line"


def parse(reply):
    """The step list in a reply: a ```json block, or failing that the first [...] in it. A list of dicts, or a problem string."""
    m = re.search(r"```(?:json)?[ \t]*\n(.*)```", reply or "", re.S)
    body = m.group(1) if m else (reply or "")[(reply or "").find("["):] if "[" in (reply or "") else ""
    try:
        steps, _ = json.JSONDecoder(strict=False).raw_decode(body.strip())
    except ValueError as e:
        return f"the steps are not valid JSON ({e})"
    if not isinstance(steps, list) or not steps or not all(isinstance(s, dict) for s in steps):
        return "the steps must be a non-empty JSON list of objects"
    return steps


def check(steps, read, plan=""):
    """Problems with a step list, one string each; [] means it can run. read(rel) gives a file's text, None when it does not exist,
    or raises ValueError for a path outside the project's editable files. Anchors in files made by an earlier step are checked when they run."""
    problems, created = [], set()
    where = re.search(r"## Where(.*?)(?=\n## |\Z)", plan, re.S)  # a function the plan's Where section names, in a file it names, needs a step
    names = re.findall(r"`([^`\s]+)`", where.group(1)) if where else []
    files = [t for t in names if "." in t.strip(".") and not t.endswith(")")]
    for sym in [t for t in names if t.isidentifier()]:
        for f in files:
            try:
                text = read(f)
            except ValueError:
                continue
            if text is not None and not isinstance(span(text, f, sym), str) and not any(str(s.get("symbol") or "").split(".")[-1] == sym for s in steps):
                problems.append(f"the plan changes {sym} in {f} but no step has symbol {sym!r}")
    for n, s in enumerate(steps, 1):
        f, edit, at = str(s.get("file") or ""), s.get("edit"), f"step {n}"
        if edit not in EDITS:
            problems.append(f"{at}: edit must be one of {', '.join(EDITS)}, not {edit!r}")
            continue
        if s.get("tests") is not None and not isinstance(s["tests"], str):
            problems.append(f"{at}: tests must be a string")
        if not str(s.get("task") or "").strip():
            problems.append(f"{at}: task is empty")
        try:
            text = read(f) if f else None
        except ValueError as e:
            problems.append(f"{at}: {e}")
            continue
        if not f:
            problems.append(f"{at}: file is missing")
        elif edit == "create":
            if not PurePosixPath(f).suffix:
                problems.append(f"{at}: give the new file an extension, like {f}.py")
            elif text is not None or f in created:
                problems.append(f"{at}: {f} already exists; use replace or insert")
            created.add(f)
        elif text is None and f not in created:
            problems.append(f"{at}: {f} does not exist; add a create step before this one")
        elif edit in ("replace", "delete") and not (s.get("symbol") or s.get("line")):
            problems.append(f"{at}: {edit} needs a symbol or a line")
        elif text is not None and (s.get("symbol") or s.get("line")) and isinstance(r := span(text, f, s.get("symbol"), s.get("line")), str):
            problems.append(f"{at}: {r}")
    return problems
