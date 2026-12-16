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
    src = "if a:\n    b\n    c\n"
    p = edit(src, 3, 3, "else:\n    d\n")  # shifting by 4 would put `else:` inside the if body: invalid; as written is valid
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
