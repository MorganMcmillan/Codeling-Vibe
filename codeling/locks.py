"""Pure edit_range: lock modes, stale check, scope, syntax check. No MCP, no model, no I/O."""
import difflib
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


def edit_range(path, text, start, end, new_text, base_hash, mode="strict", lock=None, scope=("*",), warn_shrink=True) -> Proposal:
    if ".." in path.split("/") or path.startswith("/") or not any(fnmatch(path, g) for g in scope):
        raise Rejection("not_allowed_path", path)
    if base_hash != text_hash(text):
        raise Rejection("stale", "file changed since it was read; re-read and retry")
    n = len(_lines(text))
    if not (1 <= start <= end <= n):
        raise Rejection("bad_range", f"{start}-{end} outside 1-{n}")
    flagged = False
    if lock is not None:
        if not (lock.start <= start and end <= lock.end):
            if mode == "strict":
                raise Rejection("out_of_lock", f"{start}-{end} not inside locked {lock.start}-{lock.end}")
            flagged = True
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
