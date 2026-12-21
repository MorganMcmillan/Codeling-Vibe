from codeling.steps import check, parse, span

SRC = '''import functools


@functools.cache
def load():
    return 1


class Box:
    def load(self):
        return 2

    def put(self, x):
        pass
'''


def test_span_finds_symbols_with_their_decorators_and_methods_by_class():
    assert span(SRC, "a.py", symbol="Box.put") == (13, 14)
    assert span(SRC, "a.py", symbol="Box") == (9, 14)
    assert "defined 2 times" in span(SRC, "a.py", symbol="load")  # the function and the method: ambiguous
    src = SRC.replace("    def load(self)", "    def get(self)")
    assert span(src, "a.py", symbol="load") == (4, 6)  # the decorator line is part of it
    assert "not found" in span(SRC, "a.py", symbol="nope") and "it has: load, Box, Box.load, Box.put" in span(SRC, "a.py", symbol="nope")  # the retry sees what exists
    assert "not a Python file" in span("x\n", "a.md", symbol="x")


def test_span_by_line_must_be_unique():
    assert span(SRC, "a.py", line="class Box:") == (9, 9)
    assert span(SRC, "a.py", line="  import functools  ") == (1, 1)  # surrounding spaces do not matter
    assert "appears 2 times" in span("a\nb\na\n", "a.md", line="a")
    assert "not found" in span(SRC, "a.py", line="class Crate:")
    assert "no anchor" in span(SRC, "a.py")


def test_parse_takes_a_json_fence_or_the_first_list():
    assert parse('Here:\n```json\n[{"file": "a.py"}]\n```\nDone.') == [{"file": "a.py"}]
    assert parse('Sure, the steps are [{"file": "a.py"}] and that is all.') == [{"file": "a.py"}]
    assert "not valid JSON" in parse("```json\n[{file: a.py}]\n```")
    assert "non-empty" in parse("[]") and "not valid JSON" in parse("no steps here")


def test_check_follows_creates_scope_and_anchors():
    files = {"a.py": SRC}

    def read(rel):
        if rel.endswith(".sh"):
            raise ValueError(f"not_allowed_path: {rel}")
        return files.get(rel)

    ok = [{"file": "new.py", "edit": "create", "task": "write it"}, {"file": "new.py", "edit": "insert", "task": "add more"},
          {"file": "a.py", "edit": "replace", "symbol": "Box.put", "task": "x"}, {"file": "a.py", "edit": "insert", "task": "append"}]
    assert check(ok, read) == []
    bad = [{"file": "later.py", "edit": "insert", "task": "x"}, {"file": "later.py", "edit": "create", "task": "x"},
           {"file": "a.sh", "edit": "replace", "line": "x", "task": "x"}, {"file": "a.py", "edit": "replace", "task": "x"},
           {"file": "a.py", "edit": "delete", "symbol": "gone", "task": "x"}, {"file": "a.py", "edit": "rewrite", "task": "x"},
           {"file": "a.py", "edit": "create", "task": "x"}, {"file": "noext", "edit": "create", "task": ""}]
    problems = check(bad, read)
    assert [p.split(":")[0] for p in problems] == ["step 1", "step 3", "step 4", "step 5", "step 6", "step 7", "step 8", "step 8"]
    assert "add a create step before" in problems[0] and "not_allowed_path" in problems[1] and "needs a symbol or a line" in problems[2]
    assert "not found" in problems[3] and "one of replace" in problems[4] and "already exists" in problems[5]
    assert "task is empty" in problems[6] and "extension" in problems[7]


def test_check_wants_a_step_for_every_function_the_plan_names_in_where():
    plan = "## Goal\nx\n\n## Where\n- `a.py`: `put`, `load`\n\n## Steps\n1. y"
    src = SRC.replace("    def load(self)", "    def get(self)")  # so that load is one function
    one = [{"file": "a.py", "edit": "replace", "symbol": "Box.put", "task": "t"}]
    assert check(one, lambda f: src, plan) == ["the plan changes load in a.py but no step has symbol 'load'"]
    assert check(one + [{"file": "a.py", "edit": "replace", "symbol": "load", "task": "t"}], lambda f: src, plan) == []
    assert check(one, lambda f: src) == []  # no plan, no such check


def test_parse_takes_tasks_with_raw_newlines_and_a_code_fence_inside():
    reply = 'Here:\n```json\n[{"file": "a.py", "edit": "replace", "symbol": "f", "task": "write\n```python\nreturn 1\n```\nthen stop"}]\n```\nDone.'
    got = parse(reply)
    assert got[0]["task"].startswith("write\n```python") and got[0]["symbol"] == "f"


def test_span_finds_a_module_level_constant_but_not_a_local_one():
    src = 'import json\n\nDB = "contacts.json"\nSIZE: int = 3\n\n\ndef f():\n    DB = 1\n'
    assert span(src, "a.py", symbol="DB") == (3, 3) and span(src, "a.py", symbol="SIZE") == (4, 4)
    assert "it has: DB, SIZE, f" in span(src, "a.py", symbol="nope")
