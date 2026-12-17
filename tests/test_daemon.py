import asyncio
import json
import shutil

import pytest
import websockets

from codeling.daemon import Daemon
from codeling.locks import apply_lines, text_hash


class Fixed:
    """Model that always calls one tool with fixed arguments."""
    def __init__(self, name, args):
        self.name, self.args, self.calls = name, args, 0

    async def chat(self, messages, tools, think=False, on_delta=None):
        self.calls += 1
        return {"content": "", "tool_calls": [{"id": "1", "function": {"name": self.name, "arguments": self.args}}]}


class Hang:
    async def chat(self, messages, tools, think=False, on_delta=None):
        await asyncio.sleep(60)


async def session(tmp_path, model):
    root = tmp_path / "proj"
    shutil.copytree("sample_project", root)
    d = Daemon(root, model)
    srv = await websockets.serve(d.serve, "localhost", 0)
    ws = await websockets.connect(f"ws://localhost:{srv.sockets[0].getsockname()[1]}")
    return root, d, srv, ws


async def until(ws, *types, limit=20):
    seen = []
    while True:
        m = json.loads(await asyncio.wait_for(ws.recv(), limit))
        seen.append(m)
        if m["type"] in types:
            return m, seen


PROMPT = dict(type="prompt", ref="r1", path="contacts.py", start=6, end=13, mode="strict", edit="replace", prompt="x")


async def test_prompt_uses_the_buffer_and_replies_with_its_ref(tmp_path):
    root, d, srv, ws = await session(tmp_path, Fixed("edit_range", {"new_text": "def load_contacts():\n    return []\n"}))
    buf = "import json\n" * 20
    await ws.send(json.dumps(PROMPT | dict(text=buf, start=1, end=3)))  # lines come from the buffer, not the file on disk
    m, seen = await until(ws, "proposal", "error", "no_proposal")
    assert m["type"] == "proposal" and m["ref"] == "r1" and all(x.get("ref") == "r1" for x in seen if x["type"] in ("stream", "event"))
    assert m["base_hash"] == text_hash(buf) and (root / "contacts.py").read_text().startswith("import json\n\nDB")  # disk untouched
    srv.close()


async def test_stop_cancels_the_running_prompt(tmp_path):
    root, d, srv, ws = await session(tmp_path, Hang())
    await ws.send(json.dumps(PROMPT))
    for _ in range(100):  # the daemon starts its tool server before it reads messages
        if "r1" in d.tasks:
            break
        await asyncio.sleep(0.1)
    assert "r1" in d.tasks
    await ws.send(json.dumps({"type": "cancel", "ref": "r1"}))
    m, _ = await until(ws, "cancelled", "proposal", "error")
    assert m["type"] == "cancelled" and m["ref"] == "r1"
    await asyncio.sleep(0.1)
    assert "r1" not in d.tasks
    srv.close()


async def test_two_syntax_failures_hand_over_a_malformed_proposal(tmp_path):
    model = Fixed("edit_range", {"new_text": "def load_contacts(:\n"})
    root, d, srv, ws = await session(tmp_path, model)
    await ws.send(json.dumps(PROMPT))
    m, seen = await until(ws, "proposal", "no_proposal", "error", limit=30)
    assert m["type"] == "proposal" and m["malformed"] and "def load_contacts(:" in m["new_text"]
    assert model.calls == 2  # exactly two attempts, then the user gets the last one
    assert any("failed 2 times" in x.get("text", "") for x in seen)
    srv.close()


async def test_one_failure_is_not_handed_over(tmp_path):
    class OnceBad:
        calls = 0

        async def chat(self, messages, tools, think=False, on_delta=None):
            self.calls += 1
            new = "def load_contacts(:\n" if self.calls == 1 else "def load_contacts():\n    return []\n"
            return {"content": "", "tool_calls": [{"id": "1", "function": {"name": "edit_range", "arguments": {"new_text": new}}}]}

    root, d, srv, ws = await session(tmp_path, OnceBad())
    await ws.send(json.dumps(PROMPT))
    m, _ = await until(ws, "proposal", "no_proposal", "error", limit=30)
    assert m["type"] == "proposal" and not m["malformed"]  # the retry succeeded, nothing malformed reaches the user
    srv.close()


async def test_file_save_rules(tmp_path):
    root, d, srv, ws = await session(tmp_path, Fixed("edit_range", {}))
    disk = (root / "contacts.py").read_text()
    h = text_hash(disk)
    save = lambda **k: ws.send(json.dumps(dict(type="file.save", ref="r1", path="contacts.py", disk_hash=h) | k))
    await save(text="x = (\n", source="proposal")  # a proposal may not write broken code
    m, _ = await until(ws, "error", "saved")
    assert m["type"] == "error" and "syntax_error" in m["text"] and (root / "contacts.py").read_text() == disk
    await save(text="x = 1\n", source="proposal", disk_hash="stale")
    m, _ = await until(ws, "error", "saved")
    assert "stale" in m["text"]
    await save(text="x = (\n", source="user")  # a person's own save is allowed, with a warning
    m, seen = await until(ws, "saved", "error")
    assert m["type"] == "saved" and any("syntax error" in x.get("text", "") for x in seen) and (root / "contacts.py").read_text() == "x = (\n"
    await ws.send(json.dumps(dict(type="file.save", ref="r1", path="../x.py", text="", disk_hash=h)))
    m, _ = await until(ws, "error", "saved")
    assert "not_allowed_path" in m["text"]
    srv.close()


async def test_client_vanishing_is_not_a_daemon_error(tmp_path, caplog):
    """Regression for 'connection handler failed': a TUI that exits or is killed drops the socket with no close frame."""
    import logging
    caplog.set_level(logging.ERROR)
    root, d, srv, ws = await session(tmp_path, Fixed("edit_range", {}))
    await ws.recv()  # hello
    await asyncio.sleep(1)  # let the daemon start its tool server
    ws.transport.abort()  # TCP closed with no websocket close frame
    await asyncio.sleep(1.5)
    srv.close()
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR], [r.getMessage() for r in caplog.records]


async def test_tool_call_written_in_the_thinking_is_used_when_thinking_is_on(tmp_path):
    class Rambler:
        async def chat(self, messages, tools, think=False, on_delta=None):
            reasoning = 'Hmm, I will call it:\n<tool_call>\n{"name": "edit_range", "arguments": {"new_text": "def load_contacts():\\n    return []\\n"}}'
            if on_delta:
                await on_delta("thinking", reasoning)
            return {"content": "", "reasoning_content": reasoning}

    root, d, srv, ws = await session(tmp_path, Rambler())
    await ws.send(json.dumps(PROMPT | dict(think=True)))
    m, seen = await until(ws, "proposal", "no_proposal", "error")
    assert m["type"] == "proposal" and "return []" in m["new_text"]
    assert any(x["type"] == "stream" and x["sub"] == "thinking" for x in seen)
    await ws.send(json.dumps(PROMPT | dict(think=False, ref="r2")))  # with thinking off the reasoning is not mined for calls
    m, _ = await until(ws, "proposal", "no_proposal", "error")
    assert m["type"] == "no_proposal"
    srv.close()


async def test_runaway_thinking_is_handed_back_its_notes_and_asked_to_act(tmp_path):
    class Rambler:
        def __init__(self):
            self.seen = []

        async def chat(self, messages, tools, think=False, on_delta=None):
            self.seen.append((think, messages[-1]["content"]))
            if think:  # first call: thought for ages, never called the tool
                return {"content": "", "reasoning_content": "I should return an empty list. " * 50, "_finish": "thinking_limit"}
            call = {"id": "1", "type": "function", "function": {"name": "edit_range", "arguments": json.dumps({"new_text": "def load_contacts():\n    return []\n"})}}
            return {"content": "", "tool_calls": [call]}

    m = Rambler()
    root, d, srv, ws = await session(tmp_path, m)
    await ws.send(json.dumps(PROMPT | dict(think=True)))
    r, seen = await until(ws, "proposal", "no_proposal", "error")
    assert r["type"] == "proposal" and "return []" in r["new_text"]
    assert [t for t, _ in m.seen] == [True, False]  # second call has thinking off ...
    assert "Your notes so far" in m.seen[1][1] and "return an empty list" in m.seen[1][1]  # ... but sees the first call's reasoning
    srv.close()


async def test_system_prompt_says_lines_start_at_one(tmp_path):
    class Spy:
        system = None

        async def chat(self, messages, tools, think=False, on_delta=None):
            Spy.system = messages[0]["content"]
            return {"content": "nope"}

    root, d, srv, ws = await session(tmp_path, Spy())
    for edit in ("replace", "insert", "delete"):
        Spy.system = None
        await ws.send(json.dumps(PROMPT | dict(edit=edit, ref=edit)))
        await until(ws, "no_proposal")
        assert "Line numbers start at 1" in Spy.system, edit
    srv.close()


def sse_server(chunks, delay=0.03):
    """A fake llama-server that streams `chunks` (reasoning fragments) slowly; returns (url, sent_counter, stop)."""
    import threading, time
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    sent = []

    class H(BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            try:
                for c in chunks:
                    self.wfile.write(b"data: " + json.dumps({"choices": [{"delta": {"reasoning_content": c}}]}).encode() + b"\n\n")
                    self.wfile.flush()
                    sent.append(c)
                    time.sleep(delay)
                self.wfile.write(b"data: [DONE]\n\n")
            except OSError:  # the client hung up, which is what we want to see
                pass

        def log_message(self, *a):
            pass

    srv = ThreadingHTTPServer(("localhost", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return f"http://localhost:{srv.server_address[1]}", sent, srv.shutdown


async def test_real_model_stream_stops_when_the_user_forces_output():
    from codeling.agent import Model
    url, sent, stop = sse_server([f"w{i} " for i in range(200)])  # ~6 s of thinking if left alone
    got = []

    async def on_delta(kind, text):
        got.append(text)
        return len(got) >= 5  # "the user clicked Force output" after the 5th fragment

    msg = await asyncio.wait_for(Model(url).chat([{"role": "user", "content": "x"}], [], think=1024, on_delta=on_delta), 3)
    stop()
    assert msg["_finish"] == "thinking_limit" and len(got) == 5 and msg["reasoning_content"] == "w0 w1 w2 w3 w4 "
    assert len(sent) < 50  # the stream was dropped, not read to the end


def test_context_shows_the_header_and_outline_but_never_the_locked_lines_or_their_neighbours():
    from codeling.agent import context
    from codeling.locks import Lock
    src = open("sample_project/contacts.py").read()
    c = context(src, Lock(16, 26, "strict"))  # save_contact
    assert "1: import json" in c and '3: DB = "contacts.json"' in c  # the top of the file
    assert "6: def load_contacts():" in c and "29: def find_contact(name):" in c and "36: def delete_contact(name):" in c
    assert "def save_contact" not in c and "cs.append" not in c  # nothing from inside the lock
    assert "13:" not in c and "27:" not in c  # the lines next to the lock are left out: the model copies them into its edit
    assert "read-only" in c
    assert context(src, Lock(1, len(src.splitlines()), "strict")) == ""  # nothing outside the lock: no block
    assert "import json" not in context(src, Lock(1, 3, "strict"))  # a locked header is not shown back to the model
    edited = src.replace("DB = ", "DB2 = ")  # it reads the editor's buffer, not the disk
    assert "DB2 = " in context(edited, Lock(16, 26, "strict"))
    big = "\n".join(f"import m{i}" for i in range(40)) + "\n\ndef f():\n    pass\n"
    assert context(big, Lock(42, 43, "strict")).count("import m") == 12  # the header section is capped


async def test_the_model_is_given_the_context_in_its_first_message(tmp_path):
    class Spy:
        first = None

        async def chat(self, messages, tools, think=False, on_delta=None):
            Spy.first = messages[1]["content"]
            return {"content": "nope"}

    root, d, srv, ws = await session(tmp_path, Spy())
    await ws.send(json.dumps(PROMPT | dict(start=16, end=26)))
    await until(ws, "no_proposal")
    assert 'DB = "contacts.json"' in Spy.first and "def find_contact(name)" in Spy.first and Spy.first.rstrip().endswith("Task: " + PROMPT["prompt"])
    srv.close()


async def error_for(ws, **msg):
    await ws.send(json.dumps(msg))
    m, _ = await until(ws, "error", "created", "renamed")
    return m


async def test_create_file(tmp_path):
    root, d, srv, ws = await session(tmp_path, Fixed("edit_range", {}))
    m = await error_for(ws, type="file.create", path="pkg/helpers")  # no extension: .py is added; folders are made
    assert m["type"] == "created" and m["path"] == "pkg/helpers.py" and (root / "pkg/helpers.py").read_text() == ""
    await ws.send(json.dumps(dict(type="files.get")))
    files, _ = await until(ws, "files")
    assert "pkg/helpers.py" in files["files"]
    for bad, why in [("contacts.py", "already exists"), ("../evil.py", "not_allowed_path"), ("notes.txt", "must end in .py"), ("  ", "must end in .py")]:
        m = await error_for(ws, type="file.create", path=bad)
        assert m["type"] == "error" and why in m["text"], (bad, m)
    assert not (tmp_path / "evil.py").exists()
    srv.close()


async def test_rename_file_and_it_is_committed_when_in_a_git_repo(tmp_path):
    import subprocess
    root, d, srv, ws = await session(tmp_path, Fixed("edit_range", {}))
    git = lambda *a: subprocess.run(["git", "-C", str(root), *a], capture_output=True, text=True, check=True).stdout
    git("init", "-q"); git("config", "user.email", "t@t"); git("config", "user.name", "t"); git("add", "-A"); git("commit", "-qm", "start")
    m = await error_for(ws, type="file.rename", path="contacts.py", new_path="people")
    assert (m["type"], m["new_path"]) == ("renamed", "people.py")
    assert not (root / "contacts.py").exists() and "def load_contacts" in (root / "people.py").read_text()
    assert git("status", "--porcelain").strip() == ""  # nothing left uncommitted, so the old name's removal was recorded too
    assert "rename contacts.py -> people.py" in git("log", "-1", "--format=%s") and git("branch", "--show-current").strip() == "codeling/scratch"
    for args, why in [(dict(path="contacts.py", new_path="x.py"), "does not exist"), (dict(path="people.py", new_path="people.py"), "already exists"),
                      (dict(path="people.py", new_path="../x.py"), "not_allowed_path"), (dict(path="../x.py", new_path="y.py"), "not_allowed_path")]:
        m = await error_for(ws, type="file.rename", **args)
        assert m["type"] == "error" and why in m["text"], (args, m)
    srv.close()


@pytest.mark.parametrize("buffer", ["", "\n"])  # a file with no bytes, and the editor's view of it (one blank line)
@pytest.mark.parametrize("edit,tool,args", [("insert", "insert_after", {"inserts": [{"after_text": "", "new_text": "print('hi')"}]}),
                                            ("insert", "insert_after", {"inserts": [{"new_text": "print('hi')"}]}),  # no anchor at all
                                            ("replace", "edit_range", {"new_text": "print('hi')\n"})])
async def test_the_model_can_write_into_an_empty_file(tmp_path, buffer, edit, tool, args):
    root, d, srv, ws = await session(tmp_path, Fixed(tool, args))
    (root / "empty.py").write_text("")
    await ws.send(json.dumps(PROMPT | dict(path="empty.py", start=1, end=1, edit=edit, text=buffer)))
    m, _ = await until(ws, "proposal", "no_proposal", "error")
    assert m["type"] == "proposal" and m["new_text"] == "print('hi')\n" and not m["malformed"]
    cur = (root / "empty.py").read_text()
    await ws.send(json.dumps(dict(type="file.save", ref="r1", path="empty.py", text=apply_lines(buffer, m["start"], m["end"], m["new_text"]),
                                  disk_hash=text_hash(cur), source="proposal", summary="x")))
    await until(ws, "saved")
    assert (root / "empty.py").read_text() == "print('hi')\n"
    srv.close()


async def test_ask_mode_gets_no_tools_and_returns_an_answer(tmp_path):
    class Answer:
        seen = None

        async def chat(self, messages, tools, think=False, on_delta=None):
            Answer.seen = (tools, messages[0]["content"], messages[1]["content"])
            return {"content": "  It returns [] when the file is missing.  "}

    root, d, srv, ws = await session(tmp_path, Answer())
    before = (root / "contacts.py").read_text()
    await ws.send(json.dumps(PROMPT | dict(edit="ask", prompt="what happens on error?")))
    m, _ = await until(ws, "answer", "proposal", "no_proposal", "error")
    assert m["type"] == "answer" and m["text"] == "It returns [] when the file is missing."
    tools, system, user = Answer.seen
    assert tools == [] and "Line numbers start at 1" in system and "Question: what happens on error?" in user and "def load_contacts" in user
    assert (root / "contacts.py").read_text() == before
    srv.close()


async def test_attempts_setting_hands_over_the_first_bad_proposal(tmp_path):
    bad = {"new_text": "def load_contacts(:\n"}
    for attempts, want_calls in ((1, 1), (3, 3)):  # how many failed tries before the broken draft is handed over
        m = Fixed("edit_range", bad)
        root, d, srv, ws = await session(tmp_path / str(attempts), m)
        await ws.send(json.dumps(PROMPT | dict(attempts=attempts)))
        r, _ = await until(ws, "proposal", "no_proposal", "error")
        assert r["type"] == "proposal" and r["malformed"] and m.calls == want_calls, (attempts, m.calls)
        srv.close()


async def test_a_code_block_instead_of_a_tool_call_is_used_as_the_replacement_in_replace_mode_only(tmp_path):
    from codeling.agent import fenced_code
    assert fenced_code("Sure:\n```python\ndef f():\n    return 1\n```\nDone") == "def f():\n    return 1\n"
    assert fenced_code("no code here") is None and fenced_code("```\n```") is None
    pretend = '```\n{\n  "name": "edit_range",\n  "arguments": {\n    "new_text": """\ndef f():\n    return 2\n"""\n  }\n}\n```'  # what Qwen wrote: a tool call inside a fence
    assert fenced_code(pretend) == "def f():\n    return 2\n"  # never the JSON itself, which happens to be valid Python
    assert fenced_code('```json\n{"name": "edit_range", "arguments": {}}\n```') is None

    class Prose:
        async def chat(self, messages, tools, think=False, on_delta=None):
            return {"content": "```\ndef load_contacts():\n    return []\n```"}

    root, d, srv, ws = await session(tmp_path, Prose())
    await ws.send(json.dumps(PROMPT))
    m, seen = await until(ws, "proposal", "no_proposal", "error")
    assert m["type"] == "proposal" and "return []" in m["new_text"] and any("code block" in x.get("text", "") for x in seen if x["type"] == "event")
    await ws.send(json.dumps(PROMPT | dict(edit="insert", ref="r2")))  # inserting needs anchors: a block is no use there
    m, _ = await until(ws, "proposal", "no_proposal", "error")
    assert m["type"] == "no_proposal"
    srv.close()


class UserSpy:
    seen = ""

    async def chat(self, messages, tools, think=False, on_delta=None):
        UserSpy.seen = messages[1]["content"]
        return {"content": "nope"}


async def test_context_modes_index_file_none_and_a_saved_file_shows_up_in_the_next_prompt(tmp_path):
    root, d, srv, ws = await session(tmp_path, UserSpy())
    (root / "zoo.py").write_text("def feed_zebra(food, amount=1):\n    '''Feed the zebra.'''\n    return amount\n")  # a file the open one knows nothing about
    ask = lambda **kw: ws.send(json.dumps(PROMPT | {"prompt": "feed the zebra"} | kw))
    await ask()  # default: the project index
    await until(ws, "no_proposal")
    assert "def feed_zebra(food, amount=1)" in UserSpy.seen and "zoo.py" in UserSpy.seen
    await ask(context="file")
    await until(ws, "no_proposal")
    assert "feed_zebra" not in UserSpy.seen and "Other definitions" in UserSpy.seen  # today's same-file block
    await ask(context="none")
    await until(ws, "no_proposal")
    assert "feed_zebra" not in UserSpy.seen and "Other definitions" not in UserSpy.seen and "Context from" not in UserSpy.seen
    text = (root / "contacts.py").read_text()
    await ws.send(json.dumps(dict(type="file.save", ref="s", path="contacts.py", text=text + "\n\ndef newly_saved(x):\n    return x\n", disk_hash=text_hash(text), source="user")))
    await until(ws, "saved")
    await ask(prompt="newly_saved", start=6, end=13)
    await until(ws, "no_proposal")
    assert "def newly_saved(x)" in UserSpy.seen  # picked up without any manual re-index
    srv.close()


class Replies:
    """Model with no tool calls: answers with these texts in turn, and remembers what it was offered and told."""
    def __init__(self, *texts):
        self.texts, self.tools_seen, self.messages_seen = list(texts), [], []

    async def chat(self, messages, tools, think=False, on_delta=None):
        self.tools_seen.append(tools)
        self.messages_seen.append(list(messages))  # a copy: the agent keeps appending to its list
        return {"content": self.texts.pop(0)}


BLOCK = dict(PROMPT, format="block")


async def test_block_format_takes_the_code_block_as_the_edit_and_offers_no_tools(tmp_path):
    model = Replies("Here you go:\n```python\ndef load_contacts():\n    return []\n```\nDone.")
    root, d, srv, ws = await session(tmp_path, model)
    await ws.send(json.dumps(BLOCK))
    m, _ = await until(ws, "proposal", "no_proposal", "error")
    assert m["type"] == "proposal" and m["new_text"] == "def load_contacts():\n    return []\n" and (m["start"], m["end"]) == (6, 13)  # the lock decides the lines
    assert model.tools_seen == [[]] and "```python" in model.messages_seen[0][0]["content"] and "tool" not in model.messages_seen[0][0]["content"].lower()
    srv.close()


async def test_block_format_asks_again_when_there_is_no_block_and_reports_rejections_as_a_block_request(tmp_path):
    model = Replies("I would change it to return an empty list.", "```python\ndef load_contacts(:\n```", "```python\ndef load_contacts():\n    return []\n```")
    root, d, srv, ws = await session(tmp_path, model)
    await ws.send(json.dumps(BLOCK | dict(attempts=3)))
    m, seen = await until(ws, "proposal", "no_proposal", "error", limit=30)
    assert m["type"] == "proposal" and not m["malformed"] and len(model.texts) == 0
    assert "code block" in model.messages_seen[1][-1]["content"]  # the retry asks for a block
    assert "rejected" in model.messages_seen[2][-1]["content"] and "code block" in model.messages_seen[2][-1]["content"] and "syntax_error" in model.messages_seen[2][-1]["content"]
    srv.close()


async def test_block_format_writes_a_whole_first_draft_into_an_empty_file(tmp_path):
    draft = "import pygame\n\n\ndef main():\n    pygame.init()\n\n\nmain()\n"
    model = Replies(f"```python\n{draft}```")
    root, d, srv, ws = await session(tmp_path, model)
    (root / "racing.py").write_text("")
    await ws.send(json.dumps(dict(type="prompt", ref="r1", path="racing.py", start=1, end=1, mode="strict", edit="insert", format="block", prompt="make a game")))
    m, _ = await until(ws, "proposal", "no_proposal", "error")
    assert m["type"] == "proposal", m
    assert m["new_text"] == draft and model.tools_seen == [[]]
    srv.close()


async def test_tool_format_is_still_the_default(tmp_path):
    model = Fixed("edit_range", {"new_text": "def load_contacts():\n    return []\n"})
    root, d, srv, ws = await session(tmp_path, model)
    await ws.send(json.dumps(PROMPT))
    m, _ = await until(ws, "proposal", "no_proposal", "error")
    assert m["type"] == "proposal" and model.calls == 1
    srv.close()
