import json
import sys
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

ROOT = Path(__file__).parent.parent / "sample_project"


async def call(s, name, **a):
    r = await s.call_tool(name, a)
    return json.loads(r.content[0].text)


async def test_tools(tmp_path):
    audit = tmp_path / "audit.jsonl"
    params = StdioServerParameters(command=sys.executable, args=["-m", "codeling.mcp_server", str(ROOT), str(audit)])
    async with stdio_client(params) as (r, w), ClientSession(r, w) as s:
        await s.initialize()
        names = {t.name for t in (await s.list_tools()).tools}
        assert names == {"find_files", "get_outline", "search_symbols", "read_range", "grep", "edit_range", "insert_after", "insert_at_top", "delete_lines"}
        assert "contacts.py" in (await call(s, "find_files"))["text"]
        assert "save_contact" in (await call(s, "get_outline", path="contacts.py"))["text"]
        assert "save_contact" in (await call(s, "search_symbols", query="save"))["text"]
        assert "def save_contact" in (await call(s, "grep", pattern="def save"))["text"]
        rr = (await call(s, "read_range", path="contacts.py", start=16, end=19))["text"]
        h = rr.split("\n")[0].split("=")[1]
        # the editor buffer (unsaved text) is used instead of the file when sent
        buf = "def a():\n    return 1\n"
        rb = (await call(s, "read_range", path="contacts.py", start=1, end=2, text=buf))["text"]
        assert "2:     return 1" in rb and "base_hash=" in rb
        bad = await call(s, "edit_range", path="contacts.py", start=2, end=2, new_text="    return (\n", base_hash=rb.split("\n")[0].split("=")[1], text=buf)
        assert bad["rejected"] == "syntax_error" and bad["draft"]["malformed"]  # the refused attempt comes back as a draft
        # out-of-scope path denied
        assert (await call(s, "read_range", path="../pyproject.toml", start=1, end=2))["rejected"] == "not_allowed_path"
        # strict lock rejects outside edit; inside edit yields a proposal
        bad = await call(s, "edit_range", path="contacts.py", start=5, end=5, new_text="DB = 'x'\n", base_hash=h, lock_start=16, lock_end=26)
        assert bad["rejected"] == "out_of_lock"
        ok = await call(s, "edit_range", path="contacts.py", start=17, end=17, new_text="    cs = load_contacts()  # all\n", base_hash=h, lock_start=16, lock_end=26)
        assert "proposal" in ok
        ins = await call(s, "insert_after", path="contacts.py", inserts=[{"after_text": "def save_contact(name, phone, email=None):", "new_text": "print('x')"}], base_hash=h, lock_start=16, lock_end=26)
        assert "    print('x')\n" in ins["proposal"]["new_text"]
        multi = (await call(s, "insert_after", path="contacts.py", inserts=[{"after_text": "for c in cs:", "new_text": "print('a')"}, {"after_text": "else:", "new_text": "print('b')"}], base_hash=h, lock_start=16, lock_end=26))["proposal"]
        assert (multi["start"], multi["end"]) == (18, 23) and "        print('a')\n" in multi["new_text"] and "        print('b')\n" in multi["new_text"]
        top = await call(s, "insert_at_top", path="contacts.py", new_text="print('y')", base_hash=h, lock_start=16, lock_end=26)
        assert top["proposal"]["new_text"] == "def save_contact(name, phone, email=None):\n    print('y')\n"
        one = (await call(s, "delete_lines", path="contacts.py", first_text='c["email"] = email', base_hash=h, lock_start=16, lock_end=26))["proposal"]
        assert (one["start"], one["end"], one["new_text"], one["shrinks"]) == (21, 21, "", False)
        span = (await call(s, "delete_lines", path="contacts.py", first_text='c["phone"] = phone', last_text='c["email"] = email', base_hash=h, lock_start=16, lock_end=26))["proposal"]
        assert (span["start"], span["end"]) == (20, 21)
        assert (await call(s, "delete_lines", path="contacts.py", first_text="def find_contact(name):", base_hash=h, lock_start=16, lock_end=26))["rejected"] == "bad_range"
        assert (await call(s, "insert_after", path="contacts.py", inserts=[{"after_text": "def find_contact(name):", "new_text": "print('x')"}], base_hash=h, lock_start=16, lock_end=26))["rejected"] == "bad_range"
    assert len(audit.read_text().splitlines()) >= 8


async def test_grep_uses_ripgrep_semantics_we_rely_on(tmp_path):
    proj = tmp_path / "proj"
    (proj / "pkg").mkdir(parents=True)
    (proj / ".venv").mkdir()
    (proj / "node_modules").mkdir()
    (proj / "b.py").write_text("def save(x):\n    return x\n")
    (proj / "a.py").write_text("def save_all():\n    pass\n")
    (proj / "pkg" / "c.py").write_text("def save_c():\n    pass\n")
    (proj / "notes.txt").write_text("def save in a text file\n")
    (proj / ".venv" / "v.py").write_text("def save_venv():\n    pass\n")
    (proj / "node_modules" / "n.py").write_text("def save_node():\n    pass\n")
    params = StdioServerParameters(command=sys.executable, args=["-m", "codeling.mcp_server", str(proj), str(tmp_path / "audit.jsonl")])
    async with stdio_client(params) as (r, w), ClientSession(r, w) as s:
        await s.initialize()
        text = (await call(s, "grep", pattern="def save"))["text"]
        assert text.split("\n") == ["a.py:1: def save_all():", "b.py:1: def save(x):", "pkg/c.py:1: def save_c():"]  # python files only, skipped folders left out, sorted
        assert (await call(s, "grep", pattern="def save", path="pkg"))["text"] == "pkg/c.py:1: def save_c():"  # the path argument narrows the search
        assert "b.py:1" in (await call(s, "grep", pattern=r"def (?=save\()"))["text"]  # lookahead: Python-style regex still works
        assert "grep failed" in (await call(s, "grep", pattern="def (unclosed"))["text"]  # a bad regex is a message, not a crash
        assert "not_allowed_path" in json.dumps(await call(s, "grep", pattern="x", path="../elsewhere"))


async def test_grep_cursor_pages_a_long_result(tmp_path):
    (tmp_path / "a.py").write_text("".join(f"x{i} = 1  # {'y' * 60}\n" for i in range(100)))
    params = StdioServerParameters(command=sys.executable, args=["-m", "codeling.mcp_server", str(tmp_path), str(tmp_path / "audit.jsonl")])
    async with stdio_client(params) as (r, w), ClientSession(r, w) as s:
        await s.initialize()
        first = await call(s, "grep", pattern="x")
        assert first["next_cursor"] and first["text"] != (await call(s, "grep", pattern="x", cursor=first["next_cursor"]))["text"]


async def test_grep_hit_names_the_function_it_is_in(tmp_path):
    (tmp_path / "a.py").write_text("def outer():\n    def inner():\n        zebra = 1\n    return zebra\n\nzebra = 2\n")
    params = StdioServerParameters(command=sys.executable, args=["-m", "codeling.mcp_server", str(tmp_path), str(tmp_path / "audit.jsonl")])
    async with stdio_client(params) as (r, w), ClientSession(r, w) as s:
        await s.initialize()
        out = (await call(s, "grep", pattern="zebra"))["text"].split("\n")
        assert out == ["a.py:3: zebra = 1  [in inner]", "a.py:4: return zebra  [in outer]", "a.py:6: zebra = 2"]


async def test_grep_on_a_decorator_says_what_it_decorates(tmp_path):
    (tmp_path / "a.py").write_text("def helper():\n    pass\n\n\n@tool\ndef exposed():\n    pass\n")
    params = StdioServerParameters(command=sys.executable, args=["-m", "codeling.mcp_server", str(tmp_path), str(tmp_path / "audit.jsonl")])
    async with stdio_client(params) as (r, w), ClientSession(r, w) as s:
        await s.initialize()
        assert (await call(s, "grep", pattern="^@"))["text"] == "a.py:5: @tool  [decorates exposed]"
