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
