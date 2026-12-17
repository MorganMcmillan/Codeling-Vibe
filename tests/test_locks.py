import pytest
from codeling.locks import Lock, Rejection, edit_range, text_hash, apply_lines

SRC = "def a():\n    return 1\n\n\ndef b():\n    return 2\n\n\ndef c():\n    return 3\n"
H = text_hash(SRC)
LOCK = Lock(5, 6, "strict")


def go(start, end, new, **kw):
    kw.setdefault("lock", LOCK)
    kw.setdefault("base_hash", H)
    kw.setdefault("path", "m.py")
    return edit_range(text=kw.pop("text", SRC), start=start, end=end, new_text=new, mode=kw.pop("mode", "strict"), **kw)


def code(**kw):
    with pytest.raises(Rejection) as e:
        go(**kw)
    return e.value.code


def test_inside_ok():
    assert go(6, 6, "    return 22\n").new_lock == Lock(5, 6, "strict")

def test_outside_strict():
    assert code(start=2, end=2, new="    return 9\n") == "out_of_lock"

def test_stale():
    assert code(start=6, end=6, new="    return 9\n", base_hash="nope") == "stale"

def test_drift_second_edit_contained():
    p = go(6, 6, "    x = 1\n    return x\n")  # +1 line
    text2 = apply_lines(SRC, 6, 6, p.new_text)
    assert p.new_lock == Lock(5, 7, "strict")
    # old line numbers 9-10 are now outside; line 7 inside
    with pytest.raises(Rejection):
        edit_range("m.py", text2, 9, 10, "x\n", text_hash(text2), "strict", p.new_lock)
    edit_range("m.py", text2, 7, 7, "    return x + 1\n", text_hash(text2), "strict", p.new_lock)

def test_spans_boundary():
    assert code(start=6, end=8, new="    return 9\n") == "out_of_lock"

def test_path_scope():
    assert code(start=6, end=6, new="x\n", path="../secrets.env") == "not_allowed_path"
    assert code(start=6, end=6, new="x\n", scope=("docs/*",)) == "not_allowed_path"

def test_syntax_error_nothing_applied():
    assert code(start=6, end=6, new="    return (\n") == "syntax_error"

def test_highlight_flags():
    p = go(2, 2, "    return 9\n", mode="highlight")
    assert p.flagged and "OUTSIDE" in p.summary

def test_bad_range():
    assert code(start=0, end=1, new="x\n") == "bad_range"
    assert code(start=6, end=99, new="x\n") == "bad_range"


def test_shrink_flag():
    wide = Lock(1, 10, "strict")
    assert go(1, 6, "x = 1\n", lock=wide).shrinks  # 6 lines -> 1
    assert not go(1, 2, "def a():\n    return 9\n", lock=wide).shrinks  # same size
    assert not go(1, 6, "x = 1\n", lock=wide, warn_shrink=False).shrinks  # deletes opt out


def test_syntax_error_carries_a_draft():
    with pytest.raises(Rejection) as e:
        go(6, 6, "    return (\n")
    d = e.value.draft
    assert e.value.code == "syntax_error" and d.malformed and d.new_text == "    return (\n" and "+    return (" in d.diff


def test_repeating_an_import_that_already_exists_outside_the_edit_is_rejected():
    src = "import sqlite3\n\n\ndef f():\n    return 1\n"
    h = text_hash(src)
    kw = dict(path="m.py", text=src, base_hash=h, mode="strict", lock=Lock(4, 5, "strict"))
    with pytest.raises(Rejection) as e:
        edit_range(start=4, end=5, new_text="import sqlite3\ndef f():\n    return 2\n", **kw)
    assert e.value.code == "duplicate_import" and "line 1" in e.value.detail
    assert edit_range(start=4, end=5, new_text="def f():\n    return 2\n", **kw).new_text  # without the import it is fine
    assert edit_range(start=4, end=5, new_text="import json\ndef f():\n    return json\n", **kw)  # a new import is not a duplicate
    # the import line itself may be edited: it is inside the range, so not "outside"
    kw2 = dict(kw, lock=Lock(1, 1, "strict"))
    assert edit_range(start=1, end=1, new_text="import sqlite3\n", **kw2)


BODY = "def f(a):\n    x = a + 1\n    return x\n"


def edit(src, start, end, new, path="m.py"):
    return edit_range(path=path, text=src, start=start, end=end, new_text=new, base_hash=text_hash(src), mode="strict", lock=Lock(start, end, "strict"))


def test_flat_edit_is_indented_to_the_selection():
    p = edit(BODY, 2, 3, "y = a * 2\nreturn y\n")  # the model wrote the body at column 0
    assert p.new_text == "    y = a * 2\n    return y\n" and "[re-indented +4]" in p.summary
    assert apply_lines(BODY, 2, 3, p.new_text) == "def f(a):\n    y = a * 2\n    return y\n"


def test_over_indented_edit_is_pulled_back_and_relative_structure_is_kept():
    src = "def f(a):\n    if a:\n        x = 1\n    return a\n"
    p = edit(src, 3, 3, "            if a > 1:\n                x = 2\n            else:\n                x = 3\n")  # 12 spaces, wanted 8
    assert p.new_text == "        if a > 1:\n            x = 2\n        else:\n            x = 3\n" and "[re-indented -4]" in p.summary


def test_matching_indentation_is_left_alone():
    p = edit(BODY, 3, 3, "    return x * 2\n")
    assert p.new_text == "    return x * 2\n" and "re-indented" not in p.summary


def test_text_as_written_wins_when_shifting_it_would_break_it():
    src = "a = b = c = d = 1\nif a:\n    b\n    c\n"
    p = edit(src, 4, 4, "else:\n    d\n")  # shifting by 4 would put `else:` inside the if body: invalid; as written is valid
    assert p.new_text == "else:\n    d\n" and "re-indented" not in p.summary


def test_when_nothing_is_valid_the_shifted_text_is_the_malformed_draft():
    with pytest.raises(Rejection) as e:
        edit(BODY, 2, 3, "y = (\nreturn y\n")
    assert e.value.code == "syntax_error" and e.value.draft.new_text.startswith("    y = (")


def test_blank_selection_tabs_and_non_python_are_not_touched():
    assert edit("a = 1\n\n\nb = 2\n", 2, 3, "c = 3\n").new_text == "c = 3\n"  # a blank selection has no indentation to match
    tabs = edit("def f():\n\tx = 1\n", 2, 2, "\ty = 2\n")  # tabs are left alone
    assert tabs.new_text == "\ty = 2\n" and "re-indented" not in tabs.summary
    md = edit("# t\n    code\n", 2, 2, "text\n", path="notes.md")
    assert md.new_text == "text\n"  # only Python is re-indented


def test_an_empty_file_has_a_line_one_to_write_into():
    p = edit("", 1, 1, "print('hi')\n")
    assert p.new_text == "print('hi')\n" and apply_lines("", 1, 1, p.new_text) == "print('hi')\n"
    with pytest.raises(Rejection) as e:
        edit("", 2, 2, "x = 1\n")
    assert e.value.code == "bad_range"  # but only line 1


def test_an_edit_that_drops_the_def_line_is_rejected_with_a_hint():
    """The model sometimes rewrites only the body of a locked function; the leftover lines would silently join the function above."""
    assert code(start=5, end=6, new="    return 22\n") == "lost_definition"
    with pytest.raises(Rejection) as e:
        go(5, 6, "    return 22\n")
    assert "def b()" in e.value.detail and "signature" in e.value.detail
    assert go(5, 6, "def b():\n    return 22\n").new_text  # the whole function again: fine
    assert go(5, 6, "def renamed(x):\n    return x\n").new_text  # renaming is allowed
    assert go(5, 6, "@staticmethod\ndef b():\n    return 2\n").new_text  # a decorator may come first
    assert go(6, 6, "    return 22\n").new_text  # the selection does not start at a def: nothing to keep
    assert go(5, 6, "").new_text == ""  # deleting the function is not "losing" it by accident


def test_a_commented_out_def_line_does_not_count_as_keeping_the_definition():
    assert code(start=5, end=6, new="# def b():\n    return 22\n") == "lost_definition"
    assert go(5, 6, "# the second function\ndef b():\n    return 22\n").new_text  # a comment above a real def is fine


def test_import_check_rejects_imports_that_cannot_work_and_names_the_problem():
    seen = []

    def check(mod):
        seen.append(mod)
        return "no module named 'data'; this project has rpg/data.py" if mod == "data" else None

    with pytest.raises(Rejection) as e:
        go(5, 6, "import json, data\ndef b():\n    return 22\n", import_check=check)
    assert e.value.code == "bad_import" and "rpg/data.py" in e.value.detail and seen == ["json", "data"]
    seen.clear()
    assert go(5, 6, "from .data import X\nfrom json import loads as l\nimport os.path as p\ndef b():\n    return 22\n", import_check=check).new_text
    assert seen == [".data", "json", "os.path"]
    assert go(5, 6, "def b():\n    return 'import data'\n", import_check=check).new_text  # inside a string, not a statement


def test_undefined_at_import_finds_names_used_while_the_module_loads():
    from codeling.locks import undefined_at_import as u
    names = lambda t: [n for _, n in u(t)]
    assert names("@dataclass\nclass A:\n    x: int\n") == ["dataclass"]
    assert names("from dataclasses import dataclass, field\n\n\n@dataclass\nclass A:\n    b: list = field(default_factory=list)\n") == []
    assert names("class B(Missing):\n    pass\n") == ["Missing"]
    assert names("def f(x=DEFAULT):\n    return x\n") == ["DEFAULT"]
    assert names("X = compute()\n") == ["compute"]
    assert names("def g():\n    return later()\n\n\ndef later():\n    return 1\n") == []  # function bodies run later
    assert names("def f(a: Unknown) -> Other:\n    return a\n") == []  # annotations are lazy
    assert names("class C:\n    x = 1\n    y = x + 1\n    def m(self):\n        return undefined_here\n") == []
    assert names("class C:\n    y = nothing + 1\n") == ["nothing"]
    assert names("import os\nP = os.path.join('a')\nfor i in range(3):\n    Q = i\nprint(Q)\n") == []
    assert names("try:\n    import json\nexcept ImportError as e:\n    json = None\nX = json\n") == []
    assert names("from os import *\nX = path\n") == []  # cannot tell
    assert names("def f(:\n") == []  # a syntax error is reported elsewhere
    assert names("X = [i for i in range(3)]\nY = (lambda a: a)(1)\n") == []


def test_an_edit_that_leaves_a_name_undefined_is_rejected_but_old_problems_are_not_blamed_on_it():
    src = "@dataclass\nclass A:\n    pass\n\n\nVALUE = 1\n"
    h = text_hash(src)
    with pytest.raises(Rejection) as e:
        edit_range("m.py", src, 6, 6, "VALUE = unknown_name\n", h)  # line 6 is what the edit wrote
    assert e.value.code == "undefined_name" and "unknown_name" in e.value.detail
    assert edit_range("m.py", src, 6, 6, "VALUE = 2\n", h).new_text  # the old `@dataclass` problem (lines 1-2) is not this edit's fault
    with pytest.raises(Rejection):
        edit_range("m.py", src, 1, 2, "@dataclass\nclass A:\n", h)  # but touching that line makes it this edit's business (here also a syntax error)


def test_undefined_in_functions_finds_names_a_function_uses_but_the_file_never_defines():
    from codeling.locks import undefined_in_functions as u
    names = lambda t: sorted({(f, n) for _, f, n in u(t)})
    assert names("def f():\n    return MONSTERS[1]\n") == [("f", "MONSTERS")]
    assert names("from data import MONSTERS\n\n\ndef f():\n    return MONSTERS\n") == []
    assert names("def f():\n    return later()\n\n\ndef later():\n    return 1\n") == []  # defined further down is fine
    assert names("def f(a, *rest, k=1, **kw):\n    x = [i for i in a]\n    return lambda y: (x, rest, k, kw, y)\n") == []
    assert names("class C:\n    attr = 1\n    def m(self):\n        return attr\n") == [("m", "attr")]  # class attributes are not in scope in methods
    assert names("import os\n\n\ndef f():\n    return os.getcwd(), len([]), print\n") == []
    assert names("def f():\n    import json\n    return json.dumps({})\n") == []  # a local import
    assert names("def f():\n    def g():\n        return h\n    h = 1\n    return g\n") == []  # a closure over a local
    assert names("def f():\n    return nothing_here\n\n\ndef g():\n    return also_nothing\n") == [("f", "nothing_here"), ("g", "also_nothing")]
    assert names("from os import *\n\n\ndef f():\n    return path\n") == []  # cannot tell
    assert names("def f(:\n") == []


def test_an_edit_to_a_function_that_uses_an_undefined_name_is_rejected():
    src = "A = 1\n\n\ndef f():\n    return A\n\n\ndef g():\n    return 2\n"
    h = text_hash(src)
    with pytest.raises(Rejection) as e:
        edit_range("m.py", src, 8, 9, "def g():\n    return MONSTERS\n", h)
    assert e.value.code == "undefined_name" and "MONSTERS" in e.value.detail and "`g`" in e.value.detail
    assert edit_range("m.py", src, 8, 9, "def g():\n    return A\n", h).new_text
    broken = "def f():\n    return NOPE\n\n\ndef g():\n    return 2\n"  # an old problem in f is not blamed on an edit of g
    assert edit_range("m.py", broken, 5, 6, "def g():\n    return 3\n", text_hash(broken)).new_text


def test_call_check_rejects_an_edit_whose_call_does_not_fit_and_only_looks_at_the_edited_lines():
    src = "def f():\n    return 1\n\n\ndef g():\n    return 2\n"
    h = text_hash(src)
    seen = []

    def check(text, a, b):
        seen.append((a, b))
        return "`f(1)` on line 6: too many positional arguments" if "f(1)" in text else None

    with pytest.raises(Rejection) as e:
        edit_range("m.py", src, 5, 6, "def g():\n    return f(1)\n", h, call_check=check)
    assert e.value.code == "bad_call" and "f(1)" in e.value.detail and seen == [(5, 6)]
    assert edit_range("m.py", src, 5, 6, "def g():\n    return f()\n", h, call_check=check).new_text


def test_import_regex_sees_an_import_with_a_trailing_comment():
    from codeling.locks import IMPORT
    assert IMPORT.search("    import entities  # Add this line").group(1).strip() == "entities"
    assert IMPORT.search("from .x import y  # note").group(2) == ".x"


def test_undefined_name_rejection_can_name_the_import_to_add():
    src = "def f():\n    return 1\n"
    h = text_hash(src)
    with pytest.raises(Rejection) as e:
        edit_range("m.py", src, 1, 2, "def f():\n    return make_monster('a')\n", h, defined_in=lambda n: f"from rpg.entities import {n}")
    assert "add the line `from rpg.entities import make_monster`" in e.value.detail
