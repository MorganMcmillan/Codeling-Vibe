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
    for bad, why in [("contacts.py", "already exists"), ("../evil.py", "not_allowed_path"), ("notes.txt", "not_allowed_path"), ("  ", "file name is required")]:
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


async def test_session_carries_earlier_answers_until_cleared(tmp_path):
    class Spy:
        seen = []

        async def chat(self, messages, tools, think=False, on_delta=None):
            Spy.seen.append(messages[-1]["content"])
            return {"content": "It is the helper that loads contacts."}

    root, d, srv, ws = await session(tmp_path, Spy())
    await ws.send(json.dumps(PROMPT | dict(edit="ask", prompt="what does this call?", ref="q")))
    await until(ws, "answer")
    assert "Earlier in this session" not in Spy.seen[0]
    await ws.send(json.dumps(PROMPT | dict(edit="ask", prompt="and then?", ref="q2")))
    await until(ws, "answer")
    assert "what does this call?" in Spy.seen[1] and "loads contacts" in Spy.seen[1]
    await ws.send(json.dumps({"type": "session.clear", "ref": "c"}))
    await until(ws, "event")
    await ws.send(json.dumps(PROMPT | dict(edit="ask", prompt="again", ref="q3")))
    await until(ws, "answer")
    assert "Earlier in this session" not in Spy.seen[2]
    srv.close()


async def test_at_mentions_paste_the_file_and_ignore_everything_else(tmp_path):
    class Spy:
        seen = []

        async def chat(self, messages, tools, think=False, on_delta=None):
            Spy.seen.append(messages[-1]["content"])
            return {"content": "ok"}

    root, d, srv, ws = await session(tmp_path, Spy())
    (root / "plan.md").write_text("Step one: be brief.\n")
    (tmp_path / "secret.md").write_text("outside")
    await ws.send(json.dumps(PROMPT | dict(edit="ask", prompt="follow @plan.md, use @dataclass, not @../secret.md or @nope.md", ref="m")))
    await until(ws, "answer")
    seen = Spy.seen[0]
    assert "Step one: be brief." in seen and "@plan.md" in seen
    assert "outside" not in seen and "@dataclass (" not in seen and "@nope.md (" not in seen
    srv.close()


async def test_every_text_file_is_listed_and_openable_and_markdown_is_saveable(tmp_path):
    root, d, srv, ws = await session(tmp_path, Fixed("x", "{}"))
    (root / "plan.md").write_text("# plan\n")
    (root / "notes.txt").write_text("hi\n")
    (root / "pic.png").write_bytes(b"\x89PNG\0\0")
    (root / ".hidden").mkdir()
    (root / ".hidden" / "a.py").write_text("x = 1\n")
    await ws.send(json.dumps({"type": "files.get"}))
    files = (await until(ws, "files"))[0]["files"]
    assert "plan.md" in files and "notes.txt" in files and "contacts.py" in files
    assert "pic.png" not in files and ".hidden/a.py" not in files
    await ws.send(json.dumps({"type": "file.get", "ref": "g", "path": "notes.txt"}))
    assert (await until(ws, "file"))[0]["text"] == "hi\n"
    await ws.send(json.dumps({"type": "file.save", "ref": "s", "path": "plan.md", "text": "# plan\n- [ ] step (not python\n", "disk_hash": text_hash("# plan\n")}))
    assert (await until(ws, "saved"))[0]["path"] == "plan.md"  # no syntax check on markdown
    srv.close()


async def test_block_mode_instructions_follow_the_file_type(tmp_path):
    class Spy:
        system = None

        async def chat(self, messages, tools, think=False, on_delta=None):
            Spy.system = messages[0]["content"]
            return {"content": "no block here"}

    root, d, srv, ws = await session(tmp_path, Spy())
    (root / "plan.md").write_text("# plan\n")
    for path, end, want, absent in (("contacts.py", 13, "You edit Python code", "text file"), ("plan.md", 1, "You edit a text file", "Python")):
        await ws.send(json.dumps(PROMPT | dict(path=path, start=1, end=end, format="block", ref=path)))
        await until(ws, "no_proposal")
        assert want in Spy.system and absent not in Spy.system, path
    srv.close()


def test_fenced_text_takes_the_outer_fence_and_never_an_inner_block():
    from codeling.agent import fence_for, fenced_text
    readme = "# T\n\n```python\nx = 1\n```\n\nmore\n"
    assert fenced_text("Here:\n````markdown\n" + readme + "````\nbye") == readme  # inner python block stays inside
    assert fenced_text("````\n" + readme + "````") == readme
    assert fenced_text("```\nplain\n```") == "plain\n"  # a reply that is only one plain block is fine
    assert fenced_text("```markdown\n" + readme + "```\n") == readme  # the usual small-model slip: three backticks outside, an inner block inside
    assert fenced_text("Here:\n```\nplain\n```") is None and fenced_text("```\nplain\n```\nbye") is None
    assert fenced_text(readme) is None  # no outer fence: never the inner example
    assert fenced_text("````\n" + readme) is None  # opened, never closed
    assert fenced_text("") is None and fenced_text("````\n````") is None
    assert fence_for("a\n```py\nb\n```") == "````" and fence_for("plain") == "```"


class Script:
    """Model that plays back scripted replies and records what it was offered."""
    def __init__(self, *replies):
        self.replies, self.offered = list(replies), []

    async def chat(self, messages, tools, think=False, on_delta=None):
        self.offered.append([t["function"]["name"] for t in tools])
        self.last = messages
        return self.replies.pop(0) if self.replies else {"content": "done"}


def call(name, **args):
    return {"content": "", "tool_calls": [{"id": "1", "function": {"name": name, "arguments": args}}]}


async def test_grep_file_mode_pins_the_search_to_the_open_file_and_answers(tmp_path):
    model = Script(call("grep", pattern="def ", path="find.py"), {"content": "load_contacts is at contacts.py:6"})
    root, d, srv, ws = await session(tmp_path, model)
    before = (root / "contacts.py").read_text()
    await ws.send(json.dumps(PROMPT | dict(edit="grep_file", prompt="where is load_contacts?")))
    m, seen = await until(ws, "answer", "proposal", "no_proposal", "error")
    assert m["type"] == "answer" and "contacts.py:6" in m["text"]
    assert sorted(model.offered[0]) == ["grep", "read_range", "search_symbols"]
    assert any("grep(pattern='def ', path='contacts.py'" in e.get("text", "") for e in seen)  # the model's path was replaced
    assert "grep 'def ' found:" in model.last[-1]["content"] and "contacts.py:" in model.last[-1]["content"]
    assert (root / "contacts.py").read_text() == before
    srv.close()


async def test_grep_codebase_mode_searches_other_files_and_blocks_edit_tools(tmp_path):
    model = Script(call("edit_range", new_text="x"), call("grep", pattern="def find_contact"), {"content": "in contacts.py"})
    root, d, srv, ws = await session(tmp_path, model)
    await ws.send(json.dumps(PROMPT | dict(edit="grep_codebase", prompt="where is find_contact?")))
    m, _ = await until(ws, "answer", "proposal", "no_proposal", "error")
    assert m["type"] == "answer"
    assert "not available" in model.last[-2]["content"] or "def find_contact" in model.last[-1]["content"]
    srv.close()


async def test_grep_loop_stops_after_four_steps_with_no_tools_on_the_last(tmp_path):
    model = Script(*[call("grep", pattern="def")] * 10)
    root, d, srv, ws = await session(tmp_path, model)
    await ws.send(json.dumps(PROMPT | dict(edit="grep_codebase", prompt="loop")))
    m, _ = await until(ws, "answer", "error")
    assert m["type"] == "answer" and len(model.offered) == 4 and model.offered[-1] == []
    srv.close()


async def test_grep_with_no_matches_says_so_plainly(tmp_path):
    model = Script(call("grep", pattern="zebra_feeder"), {"content": "not found"})
    root, d, srv, ws = await session(tmp_path, model)
    await ws.send(json.dumps(PROMPT | dict(edit="grep_codebase", prompt="where is the zebra fed?")))
    m, _ = await until(ws, "answer", "error")
    fed = model.last[-1]["content"]
    assert m["text"] == "not found" and "found no matches" in fed and '{"text"' not in fed
    srv.close()


async def test_a_grep_the_model_only_suggests_is_run_once(tmp_path):
    say = {"content": "Call grep with the pattern `load_contacts` to confirm."}
    model = Script(say, say, {"content": "unused"})
    root, d, srv, ws = await session(tmp_path, model)
    await ws.send(json.dumps(PROMPT | dict(edit="grep_codebase", prompt="where are contacts loaded?")))
    m, seen = await until(ws, "answer", "error")
    assert sum("tool grep(pattern='load_contacts'" in e.get("text", "") for e in seen) == 1  # run the first time, not again
    assert "grep 'load_contacts' found:" in model.last[-1]["content"] and m["text"].startswith("Call grep")
    srv.close()


def test_strip_echo_drops_our_feedback_header():
    from codeling.agent import strip_echo
    assert strip_echo('Tool result: {"text": "a.py:1: x"}\n\nAnswer: x is at a.py:1') == "x is at a.py:1"
    assert strip_echo("grep 'x' found:\na.py:1: x\n\nIt is at a.py:1.") == "It is at a.py:1."
    assert strip_echo("It is at a.py:1.") == "It is at a.py:1."


async def test_the_same_grep_twice_is_not_run_again(tmp_path):
    model = Script(call("grep", pattern="def"), call("grep", pattern="def"), {"content": "ok"})
    root, d, srv, ws = await session(tmp_path, model)
    await ws.send(json.dumps(PROMPT | dict(edit="grep_codebase", prompt="q")))
    m, seen = await until(ws, "answer", "error")
    assert m["text"] == "ok" and sum("tool grep(" in e.get("text", "") for e in seen) == 1 and "already searched" in model.last[-1]["content"]
    srv.close()


class Capped(Script):
    """Script that also records the max_tokens it was given on each call."""
    max_tokens = None

    async def chat(self, messages, tools, think=False, on_delta=None):
        self.caps = getattr(self, "caps", []) + [self.max_tokens]
        return await super().chat(messages, tools, think, on_delta)


async def test_plan_mode_greps_writes_a_plan_file_and_never_proposes(tmp_path):
    model = Capped(call("grep", pattern="def save_contact"), {"content": "## Goal\nValidate email.\n## Steps\n1. Check '@' in save_contact."})
    root, d, srv, ws = await session(tmp_path, model)
    before = (root / "contacts.py").read_text()
    await ws.send(json.dumps(PROMPT | dict(edit="plan_codebase", prompt="validate the email")))
    m, _ = await until(ws, "plan", "answer", "proposal", "no_proposal", "error")
    assert m["type"] == "plan" and m["text"].startswith("## Goal")
    assert m["file"] == ".codeling/plans/plan-1.md" and (root / m["file"]).read_text() == m["text"]
    assert (root / ".codeling/.gitignore").read_text() == "*\n"  # plans never get committed
    assert sorted(model.offered[0]) == ["grep", "read_range", "search_symbols"] and model.caps == [None, None]  # search steps are not cut at 300 tokens
    assert "smaller model will carry it out one place at a time" in model.last[0]["content"]
    assert "Bad step:" in model.last[0]["content"] and "Good step:" in model.last[0]["content"] and "ONE function, class or constant per step" in model.last[0]["content"]
    assert (root / "contacts.py").read_text() == before and "Plan for contacts.py" in d.notes[-1]
    srv.close()


async def test_an_executor_runs_the_edit_instead_of_the_planner(tmp_path, monkeypatch):
    import codeling.daemon as daemon
    planner, local = Hang(), Fixed("edit_range", {"new_text": "def load_contacts():\n    return []\n"})
    root, d, srv, ws = await session(tmp_path, local)
    d.model = planner  # a cloud planner is in use; d.local is the local model
    await ws.send(json.dumps(PROMPT | dict(executor="local", prompt="Implement this plan: ...")))
    m, _ = await until(ws, "proposal", "no_proposal", "error")
    assert m["type"] == "proposal" and local.calls == 1
    made = []
    monkeypatch.setattr(daemon, "CloudModel", lambda key, model_id: made.append((key, model_id)) or local)
    await ws.send(json.dumps(PROMPT | dict(ref="r2", executor="claude-sonnet-5-5", key="sk-ant-x")))
    m, _ = await until(ws, "proposal", "no_proposal", "error")
    assert m["type"] == "proposal" and made == [("sk-ant-x", "claude-sonnet-5-5")]
    srv.close()


def test_plain_pattern_drops_guessed_anchors_but_keeps_definition_listing():
    from codeling.agent import plain_pattern
    assert plain_pattern("^zebra$") == "zebra" and plain_pattern("^zebra_count =") == "zebra_count"
    assert plain_pattern("a\\|b\\|c") == "a|b|c"
    assert plain_pattern("^def |^class |^@") == "^def |^class |^@" and plain_pattern("a|b") == "a|b"


async def test_an_answer_citing_a_line_no_tool_showed_is_flagged(tmp_path):
    model = Script(call("grep", pattern="def load_contacts"), {"content": "It is at contacts.py:6 and also at contacts.py:99."})
    root, d, srv, ws = await session(tmp_path, model)
    await ws.send(json.dumps(PROMPT | dict(edit="grep_codebase", prompt="where?")))
    m, _ = await until(ws, "answer", "error")
    assert "contacts.py:99" in m["text"].split("check before trusting:")[1] and "contacts.py:6" not in m["text"].split("check before trusting:")[1]
    srv.close()


async def test_a_snake_case_guess_with_no_match_is_retried_by_its_words(tmp_path):
    model = Script(call("grep", pattern="load_nothing"), {"content": "ok"})
    root, d, srv, ws = await session(tmp_path, model)
    await ws.send(json.dumps(PROMPT | dict(edit="grep_codebase", prompt="q")))
    m, seen = await until(ws, "answer", "error")
    assert any("searching its words instead: load|nothing" in e.get("text", "") for e in seen)
    assert "grep 'load|nothing' found:" in model.last[-1]["content"]  # `load` matches def load_contacts
    srv.close()


async def test_the_model_can_edit_a_plan_file_and_plan_save_writes_it_back_but_only_there(tmp_path):
    plan = "## Goal\nValidate.\n## Steps\n1. Check it.\n"
    model = Fixed("edit_range", {"new_text": "## Goal\nValidate the email.\n## Steps\n1. Check it.\n"})
    root, d, srv, ws = await session(tmp_path, model)
    (root / ".codeling/plans").mkdir(parents=True)
    (root / ".codeling/plans/plan-1.md").write_text(plan)
    await ws.send(json.dumps(PROMPT | dict(path=".codeling/plans/plan-1.md", start=1, end=4, text=plan, prompt="be specific")))
    m, _ = await until(ws, "proposal", "no_proposal", "error")
    assert m["type"] == "proposal" and "Validate the email." in m["new_text"]  # a plan file is an ordinary .md file to the editor tools
    await ws.send(json.dumps(dict(type="plan.save", ref="r1", path=".codeling/plans/plan-1.md", text="approved\n")))
    await ws.send(json.dumps(dict(type="plan.save", ref="r1", path="contacts.py", text="x = 1\n")))
    m, _ = await until(ws, "error")
    assert "not_allowed_path" in m["text"] and (root / ".codeling/plans/plan-1.md").read_text() == "approved\n" and "x = 1" not in (root / "contacts.py").read_text()
    srv.close()


async def test_an_answer_cut_short_by_the_tool_call_cap_is_asked_for_again(tmp_path):
    model = Script({"content": "The tools are a, b,", "_finish": "length"}, {"content": "The tools are a, b, c."})
    root, d, srv, ws = await session(tmp_path, model)
    await ws.send(json.dumps(PROMPT | dict(edit="grep_codebase", prompt="q")))
    m, _ = await until(ws, "answer", "error")
    assert m["text"] == "The tools are a, b, c." and model.offered[1] == []
    srv.close()


def test_grep_feedback_says_when_the_result_was_cut_off():
    from codeling.agent import grep_feedback
    assert "CUT OFF" in grep_feedback("x", json.dumps({"text": "a.py:1: x", "next_cursor": 2000}))
    assert "CUT OFF" not in grep_feedback("x", json.dumps({"text": "a.py:1: x", "next_cursor": None}))


async def test_a_grep_result_cut_at_the_cap_is_followed_to_the_end_in_code(tmp_path):
    model = Script(call("grep", pattern="def"), {"content": "ok"})
    root, d, srv, ws = await session(tmp_path, model)
    for i in range(60):  # about 4000 characters of hits, one per file (a single file's hits are capped)
        (root / f"big{i:02d}.py").write_text(f"def f{i:03d}_{'x' * 60}(): pass\n")
    await ws.send(json.dumps(PROMPT | dict(edit="grep_codebase", prompt="q")))
    await until(ws, "answer", "error")
    fed = model.last[-1]["content"]
    assert "f059_" in fed and "CUT OFF" not in fed
    srv.close()


async def test_locate_feeds_the_problems_back_once_then_returns_the_steps(tmp_path):
    bad = '```json\n[{"file": "contacts.py", "edit": "replace", "symbol": "nope", "task": "x"}]\n```'
    good = '```json\n[{"file": "contacts.py", "edit": "replace", "symbol": "save_contact", "task": "validate"}, {"file": "v.py", "edit": "create", "task": "helper"}]\n```'
    model = Capped({"content": bad}, {"content": good})
    root, d, srv, ws = await session(tmp_path, model)
    await ws.send(json.dumps(PROMPT | dict(edit="locate", prompt="## Goal\nValidate.")))
    m, seen = await until(ws, "steps", "error")
    assert m["type"] == "steps" and [s["file"] for s in m["steps"]] == ["contacts.py", "v.py"]
    assert any("steps were refused" in e.get("text", "") and "'nope' not found" in e["text"] for e in seen)
    assert "Problems: step 1" in model.last[1]["content"] and "Request: ## Goal" in model.last[1]["content"]  # the retry sees why, and the plan is a request
    assert "ONLY a ```json block" in model.last[0]["content"] and model.caps == [None, None]
    srv.close()


async def test_locate_gives_up_after_two_unusable_replies(tmp_path):
    model = Capped({"content": "I would change save_contact."}, {"content": '[{"file": "x.py", "edit": "insert", "task": "t"}]'})
    root, d, srv, ws = await session(tmp_path, model)
    await ws.send(json.dumps(PROMPT | dict(edit="locate", prompt="plan")))
    m, _ = await until(ws, "steps", "error")
    assert m["type"] == "error" and "x.py does not exist" in m["text"] and len(model.caps) == 2
    srv.close()


async def test_shell_runs_in_the_project_and_the_models_next_prompt_carries_its_output(tmp_path):
    root, d, srv, ws = await session(tmp_path, Fixed("edit_range", {"new_text": "x\n"}))
    await ws.send(json.dumps(dict(type="shell", ref="r1", cmd="echo seen-by-model; ls contacts.py; exit 3")))
    m, _ = await until(ws, "shell", "error")
    assert m["code"] == 3 and "seen-by-model" in m["text"] and "contacts.py" in m["text"]  # ran in the project folder
    assert "seen-by-model" in d.memo() and "exit 3" in d.memo()
    srv.close()


async def test_a_step_that_names_tests_gets_the_failure_back_and_the_project_is_untouched(tmp_path):
    model = Replies("```python\ndef load_contacts():\n    return []\n```", "```python\ndef load_contacts():\n    return ['x']\n```")
    root, d, srv, ws = await session(tmp_path, model)
    (root / "test_contacts.py").write_text("from contacts import load_contacts\n\n\ndef test_load_gives_x():\n    assert load_contacts() == ['x']\n")
    await ws.send(json.dumps(BLOCK | dict(tests="test_load_gives_x")))
    m, seen = await until(ws, "proposal", "no_proposal", "error")
    assert "['x']" in m["new_text"] and "NOT VERIFIED" not in m.get("summary", "")
    assert any("the tests fail on that edit" in str(x.get("text", "")) and "assert [] == ['x']" in str(x.get("text", "")) for x in seen)
    assert "tests fail with your edit" in model.messages_seen[1][-1]["content"] and "return ['x']" not in (root / "contacts.py").read_text()
    srv.close()


async def test_the_executor_reads_the_source_of_the_tests_a_step_names(tmp_path):
    model = Replies("```python\ndef load_contacts():\n    return ['x']\n```")
    root, d, srv, ws = await session(tmp_path, model)
    (root / "test_contacts.py").write_text("from contacts import load_contacts\n\n\ndef test_load_gives_x():\n    assert load_contacts() == ['x']\n\n\ndef test_other():\n    assert 0\n")
    await ws.send(json.dumps(BLOCK | dict(tests="test_load_gives_x")))
    await until(ws, "proposal", "error")
    seen = model.messages_seen[0][-1]["content"]
    assert "These tests must pass" in seen and "assert load_contacts() == ['x']" in seen and "assert 0" not in seen  # only the named test's body
    srv.close()


async def test_test_names_in_the_task_text_gate_the_step_too(tmp_path):
    model = Replies("```python\ndef load_contacts():\n    return []\n```", "```python\ndef load_contacts():\n    return ['x']\n```")
    root, d, srv, ws = await session(tmp_path, model)
    (root / "test_contacts.py").write_text("from contacts import load_contacts\n\n\ndef test_load_gives_x():\n    assert load_contacts() == ['x']\n")
    await ws.send(json.dumps(BLOCK | dict(prompt="make test_load_gives_x pass")))
    m, _ = await until(ws, "proposal", "error")
    assert "['x']" in m["new_text"] and len(model.messages_seen) == 2
    srv.close()


async def test_the_planner_writes_the_algorithm_for_a_different_executor_from_the_function_and_the_tests(tmp_path):
    planner, executor = Replies("1. return a list holding the string x"), Replies("```python\ndef load_contacts():\n    return ['x']\n```")
    root, d, srv, ws = await session(tmp_path, planner)
    d.local = executor
    (root / "test_contacts.py").write_text("from contacts import load_contacts\n\n\ndef test_load_gives_x():\n    assert load_contacts() == ['x']\n")
    await ws.send(json.dumps(BLOCK | dict(executor="local", tests="test_load_gives_x")))
    m, _ = await until(ws, "proposal", "error")
    assert "['x']" in m["new_text"]
    assert "def load_contacts" in planner.messages_seen[0][-1]["content"] and "assert load_contacts()" in planner.messages_seen[0][-1]["content"]
    assert "Follow this algorithm:\n1. return a list holding the string x" in executor.messages_seen[0][-1]["content"]
    srv.close()


async def test_when_the_executors_edit_fails_the_planner_advises_and_the_executor_gets_the_advice(tmp_path):
    planner = Replies("1. spec", "1. the list must hold the string x")
    executor = Replies("```python\ndef load_contacts():\n    return []\n```", "```python\ndef load_contacts():\n    return ['x']\n```")
    root, d, srv, ws = await session(tmp_path, planner)
    d.local = executor
    (root / "test_contacts.py").write_text("from contacts import load_contacts\n\n\ndef test_load_gives_x():\n    assert load_contacts() == ['x']\n")
    await ws.send(json.dumps(BLOCK | dict(executor="local", tests="test_load_gives_x")))
    m, _ = await until(ws, "proposal", "error")
    assert "['x']" in m["new_text"] and "return []" in planner.messages_seen[1][-1]["content"] and "assert [] == ['x']" in planner.messages_seen[1][-1]["content"]
    assert "The planner says:\n1. the list must hold the string x" in executor.messages_seen[1][-1]["content"]
    srv.close()


async def test_the_executor_of_a_step_gets_the_approved_plan_with_its_task(tmp_path):
    planner, executor = Replies("```json\n[{\"file\": \"contacts.py\", \"edit\": \"replace\", \"symbol\": \"load_contacts\", \"task\": \"t\"}]\n```"), Replies("```python\ndef load_contacts():\n    return []\n```")
    root, d, srv, ws = await session(tmp_path, planner)
    d.local = executor
    await ws.send(json.dumps(PROMPT | dict(edit="locate", prompt="## Where\n- `contacts.py`: `load_contacts`\nUSE-THIS-ALGORITHM")))
    await until(ws, "steps", "error")
    await ws.send(json.dumps(BLOCK | dict(executor="local", use_plan=True)))
    await until(ws, "proposal", "error")
    assert "USE-THIS-ALGORITHM" in executor.messages_seen[0][-1]["content"]
    executor.texts.append("```python\ndef load_contacts():\n    return []\n```")
    await ws.send(json.dumps(BLOCK | dict(executor="local")))  # a step of a different job: no plan
    await until(ws, "proposal", "error")
    assert "USE-THIS-ALGORITHM" not in executor.messages_seen[1][-1]["content"]
    (root / ".codeling/plans").mkdir(parents=True)
    await ws.send(json.dumps(dict(type="plan.save", ref="r1", path=".codeling/plans/plan-1.md", text="SAVED-PLAN")))
    executor.texts.append("```python\ndef load_contacts():\n    return []\n```")
    await ws.send(json.dumps(BLOCK | dict(executor="local", use_plan=True)))
    await until(ws, "proposal", "error")
    assert "SAVED-PLAN" in executor.messages_seen[2][-1]["content"]  # plan.save keeps what was approved, tweaks included
    srv.close()


async def test_a_step_on_a_function_runs_its_test_function_tests_even_when_none_are_named(tmp_path):
    model = Replies("```python\ndef load_contacts():\n    return []\n```", "```python\ndef load_contacts():\n    return ['x']\n```")
    root, d, srv, ws = await session(tmp_path, model)
    (root / "test_contacts.py").write_text("from contacts import load_contacts\n\n\ndef test_load_contacts_gives_x():\n    assert load_contacts() == ['x']\n")
    await ws.send(json.dumps(BLOCK | dict(executor="local")))
    d.local = model
    m, _ = await until(ws, "proposal", "error")
    assert "['x']" in m["new_text"] and len(model.messages_seen) == 2
    srv.close()


async def test_plan_file_pins_the_planners_grep_to_the_open_file_and_plan_codebase_does_not(tmp_path):
    seen = {}
    for edit in ("plan_file", "plan_codebase"):
        model = Capped(call("grep", pattern="def save_contact"), {"content": "## Goal\nx\n"})
        root, d, srv, ws = await session(tmp_path / edit, model)
        (root / "other.py").write_text("def save_contact_elsewhere():\n    pass\n")
        await ws.send(json.dumps(PROMPT | dict(edit=edit, prompt="validate")))
        m, _ = await until(ws, "plan", "error")
        assert m["type"] == "plan"
        seen[edit] = json.dumps(model.last)
        srv.close()
    assert "other.py" not in seen["plan_file"] and "other.py" in seen["plan_codebase"]


async def test_a_model_that_is_still_loading_is_waited_for_not_reported_as_a_503():
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from codeling.agent import Model
    health = []

    class H(BaseHTTPRequestHandler):
        def do_GET(self):  # llama-server: 503 on /health until the model is loaded
            health.append(1)
            self.send_response(503 if len(health) == 1 else 200)
            self.end_headers()

        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            self.send_response(503 if len(health) < 2 else 200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            self.wfile.write(b"data: " + json.dumps({"choices": [{"delta": {"content": "hi"}}]}).encode() + b"\n\ndata: [DONE]\n\n")

        def log_message(self, *a):
            pass

    srv = ThreadingHTTPServer(("localhost", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    msg = await Model(f"http://localhost:{srv.server_address[1]}").chat([{"role": "user", "content": "x"}], [])
    srv.shutdown()
    assert msg["content"] == "hi" and len(health) == 2
