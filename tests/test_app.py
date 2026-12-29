import asyncio
import json
import shutil
from contextlib import asynccontextmanager

import websockets
from rich.text import Text
from textual.widgets import Button, Collapsible, Input, OptionList, Static

from codeling.agent import Model
from codeling.app import Answer, BatchScreen, CodelingApp, EditorScreen, NameScreen, PlanScreen, SettingsScreen, Slider
from codeling.daemon import Daemon


class Script:
    """Model that replies with edit_range calls from a list, one per model call (the last one repeats)."""
    def __init__(self, *new_texts, name="edit_range"):
        self.new_texts, self.n, self.name, self.tools = new_texts, 0, name, None

    async def chat(self, messages, tools, think=False, on_delta=None):
        self.tools = {t["function"]["name"] for t in tools}
        new = self.new_texts[min(self.n, len(self.new_texts) - 1)]
        self.n += 1
        return {"content": "", "tool_calls": [{"id": str(self.n), "function": {"name": self.name, "arguments": {"new_text": new}}}]}


class Hang:
    async def chat(self, messages, tools, think=False, on_delta=None):
        await asyncio.sleep(60)


class Thinker:
    """Thinks (streaming) until the user forces output; then, with thinking off, gives up quietly."""
    def __init__(self):
        self.calls = []

    async def chat(self, messages, tools, think=False, on_delta=None):
        self.calls.append((think, messages[-1]["content"][:20]))
        if think:
            for _ in range(200):
                await asyncio.sleep(0.05)
                if await on_delta("thinking", "hmm "):  # the daemon says: the user wants output now
                    return {"content": "", "reasoning_content": "hmm", "_finish": "thinking_limit"}
        return {"content": "nope"}


class Rec:
    """Records which tools it was offered and never calls one."""
    tools = think = None

    async def chat(self, messages, tools, think=False, on_delta=None):
        self.tools, self.think = {t["function"]["name"] for t in tools}, think
        return {"content": "nope"}


DEF = "def save_contact(name, phone, email=None):\n"
DOC = lambda s: f'    """{s}"""\n'
LOAD = "    cs = load_contacts()\n"


@asynccontextmanager
async def running(tmp_path, model, size=(140, 50), in_herdr=False):
    root = tmp_path / "proj"
    shutil.copytree("sample_project", root)
    d = Daemon(root, model)
    async with websockets.serve(d.serve, "localhost", 0) as srv:
        app = CodelingApp(f"ws://localhost:{srv.sockets[0].getsockname()[1]}", settings_path=tmp_path / "settings.json", in_herdr=in_herdr)
        app.settings["format"] = "tool"  # these tests drive fake models that call tools
        async with app.run_test(size=size) as pilot:
            await pilot.pause(1)
            yield app, pilot, root, d


async def wait(pilot, cond, secs=15):
    for _ in range(int(secs * 10)):
        if cond():
            return
        await pilot.pause(0.1)
    raise AssertionError("timed out waiting")


async def open_file(app, pilot):
    app.query_one("#files", OptionList).focus()
    await pilot.press("down", "enter")
    await wait(pilot, lambda: app.main.path)


async def highlight_save_contact(app, pilot):  # lines 16-17 of the sample
    for _ in range(15):
        await pilot.press("down")
    await pilot.press("shift+down")
    assert app.main.ed.sel() == (15, 16)


async def prompt(app, pilot, text="docstring"):
    await pilot.press("enter")  # Enter in normal mode jumps to the prompt
    assert app.focused.id == "prompt"
    await pilot.press(*text, "enter")


def suggested(app):  # a proposed edit is waiting in the editor on screen
    return bool((p := app.pane()) and p.suggestion)


def screen_text(app):
    return str(app.pane().query_one("#code").render())


def read(root):
    return (root / "contacts.py").read_text()


async def test_edit_flow_approve_saves(tmp_path):
    async with running(tmp_path, Script(DEF + DOC("Add or update.") + LOAD)) as (app, pilot, root, d):
        await open_file(app, pilot)
        await highlight_save_contact(app, pilot)
        await prompt(app, pilot)
        await wait(pilot, lambda: suggested(app))
        await pilot.click("#approve")
        await wait(pilot, lambda: '"""Add or update."""' in read(root))
        await wait(pilot, lambda: not app.main.ed.modified)
        assert app.main.lock == (15, 17)  # the lock grew by the inserted line


async def test_scroll_wheel_and_drag(tmp_path):
    async with running(tmp_path, Rec(), size=(100, 30)) as (app, pilot, root, d):
        (root / "contacts.py").write_text("".join(f"x{i} = {i}\n" for i in range(1, 121)))
        await open_file(app, pilot)
        wrap = app.main.query_one("#codewrap")
        for _ in range(60):  # cursor goes far below the view -> the view follows
            await pilot.press("down")
        await pilot.pause(0.3)
        assert app.main.ed.row == 60 and wrap.scroll_offset.y > 0
        y0 = wrap.scroll_offset.y
        wrap.scroll_up(animate=False)  # what the wheel does
        await pilot.pause(0.2)
        assert wrap.scroll_offset.y < y0
        wrap.scroll_to(y=0, animate=False)
        await pilot.pause(0.2)
        await pilot.mouse_down("#code", offset=(8, 3))
        await pilot.hover("#code", offset=(8, 7))
        await pilot.mouse_up("#code", offset=(8, 7))
        assert (app.main.ed.anchor, app.main.ed.row) == (3, 7)


async def test_live_dropdown(tmp_path):
    async with running(tmp_path, Rec(), size=(100, 30)) as (app, pilot, root, d):
        await app.main.start_live()
        c = app.main.live
        assert c.collapsed
        app.main.live_append("thinking", "step one ")
        app.main.live_append("tool", "edit_range ")
        app.main.tick()
        assert "model is working" in str(c.title)
        c.collapsed = False
        await pilot.pause(0.2)
        assert str(app.main.live_text) == "step one edit_range "
        app.main.end_live()
        assert "model output (20 chars" in str(c.title) and app.main.live is None


async def test_stop_button_and_key(tmp_path):
    async with running(tmp_path, Hang()) as (app, pilot, root, d):
        await open_file(app, pilot)
        await prompt(app, pilot, "go")
        await wait(pilot, lambda: d.tasks)
        assert app.main.query_one("#stop").display  # Stop only shows while the model works
        await pilot.click("#stop")
        await wait(pilot, lambda: app.main.busy_since is None)
        assert "stopped" in str(app.main.query_one(Collapsible).title) and not app.main.query_one("#stop").display
        await prompt(app, pilot, "again")  # and F6 does the same
        await wait(pilot, lambda: d.tasks)
        await pilot.press("f6")
        await wait(pilot, lambda: app.main.busy_since is None and not d.tasks)


async def test_force_output_button_and_key_cut_thinking_short(tmp_path):
    m = Thinker()
    async with running(tmp_path, m) as (app, pilot, root, d):
        app.settings["think"] = 1024  # thinking is off by default now (the default model has no thinking mode)
        await open_file(app, pilot)
        await prompt(app, pilot, "go")
        await wait(pilot, lambda: d.tasks and app.main.live_text.plain.count("hmm") > 1)
        assert app.main.query_one("#force").display  # only shown while the model works
        await pilot.click("#force")
        await wait(pilot, lambda: app.main.busy_since is None)
        assert [c[0] for c in m.calls] == [1024, False]  # forced: the next call has thinking off ...
        assert "Your notes so far" in m.calls[1][1] and not app.main.query_one("#force").display  # ... and gets the model's notes
        await prompt(app, pilot, "again")  # F8 does the same
        await wait(pilot, lambda: d.tasks and app.main.live_text.plain.count("hmm") > 1)
        await pilot.press("f8")
        await wait(pilot, lambda: app.main.busy_since is None and not d.tasks)
        assert [c[0] for c in m.calls] == [1024, False, 1024, False]


async def test_tweak_edits_a_scratch_copy_of_the_whole_file(tmp_path):
    first = DEF + DOC("First.") + LOAD
    async with running(tmp_path, Script(first, DOC("Second."))) as (app, pilot, root, d):
        await open_file(app, pilot)
        original = app.main.ed.text()
        await highlight_save_contact(app, pilot)
        await prompt(app, pilot)
        await wait(pilot, lambda: suggested(app))
        await pilot.press("space")
        pane = app.main
        assert pane.scratch and not pane.suggestion and len(app.screen_stack) == 1  # same editor, no popup
        assert '"""First."""' in pane.ed.text() and pane.ed.row == 16 and pane.ed.window == (0, len(pane.ed.lines) - 1)  # the whole file, applied
        assert "17*" in screen_text(app) and read(root) == open("sample_project/contacts.py").read()
        await pilot.press("g", "A", "space", "#", "h", "i", "escape")  # outside the proposed lines
        assert pane.ed.lines[0] == "import json #hi"
        for _ in range(16):
            await pilot.press("j")
        await prompt_in(pane, pilot, "again")
        await wait(pilot, lambda: suggested(app))  # a suggestion inside the scratch copy
        await pilot.press("tab")
        assert pane.scratch and '"""Second."""' in pane.ed.lines[16] and "Second" not in read(root)
        await app.open_path("contacts_output.py")
        assert pane.path == "contacts.py" and pane.scratch  # the scratch copy is not thrown away
        await pilot.press("tab")  # done: review the whole change against the file
        assert suggested(app) and not pane.scratch and pane.ed.text() == original
        assert "+import json #hi" in screen_text(app) and "tweaked" in str(pane.query_one("#head").render())
        await pilot.press("tab")
        await wait(pilot, lambda: '"""Second."""' in read(root))
        assert read(root).startswith("import json #hi\n")


async def test_discarding_a_tweak_returns_to_the_suggestion_as_it_was(tmp_path):
    async with running(tmp_path, Script(DEF + DOC("First.") + LOAD)) as (app, pilot, root, d):
        await open_file(app, pilot)
        await highlight_save_contact(app, pilot)
        await prompt(app, pilot)
        await wait(pilot, lambda: suggested(app))
        after = app.main.suggestion.after
        await pilot.press("space", "g", "d", "q")
        assert suggested(app) and app.main.suggestion.after == after and not app.main.suggestion.tweaked


async def test_a_suggestion_for_a_file_you_left_is_discarded(tmp_path):
    gate = asyncio.Event()

    class Slow(Script):
        async def chat(self, *a, **k):
            await gate.wait()
            return await super().chat(*a, **k)

    async with running(tmp_path, Slow("x = 1\n")) as (app, pilot, root, d):
        await open_file(app, pilot)
        await prompt(app, pilot, "go")
        await app.open_path("contacts_output.py")
        await wait(pilot, lambda: app.main.path == "contacts_output.py")
        gate.set()
        await wait(pilot, lambda: app.main.busy_since is None)
        assert not suggested(app)
        assert "suggestion discarded: it was made for contacts.py" in " ".join(str(w.render()) for w in app.main.query("#log Static"))


async def prompt_in(pane, pilot, text):
    await pilot.press("enter")
    await pilot.press(*text, "enter")


async def test_malformed_after_two_failures_can_be_fixed_by_tweak(tmp_path):
    async with running(tmp_path, Script("def save_contact(:\n")) as (app, pilot, root, d):
        await open_file(app, pilot)
        for _ in range(15):
            await pilot.press("down")
        await prompt(app, pilot, "go")
        await wait(pilot, lambda: suggested(app), secs=30)
        assert d.model.n == 2  # two attempts, then the draft is handed over
        assert app.pane().query_one("#approve", Button).disabled
        assert "MALFORMED" in str(app.pane().query_one("#warn").render())
        await pilot.click("#tweak_btn")
        await pilot.press("c", *"def save_contact(name):", "escape")  # c replaces the line, then type the fix
        assert app.main.ed.lines[15] == "def save_contact(name):"
        await pilot.click("#approve")  # "Review"
        await pilot.pause(0.5)  # a button ignores a second click during its press animation
        assert not app.pane().query_one("#approve", Button).disabled  # it compiles now, so it can be accepted
        await pilot.click("#approve")
        await wait(pilot, lambda: "def save_contact(name):" in read(root))


class FakeClip:
    """Stands in for the system clipboard so tests never touch the real one."""
    def __init__(self, text=""):
        self.text, self.works = text, True

    def copy(self, t):
        self.text = t
        return self.works

    def paste(self):
        return self.text if self.works else None


async def test_vim_keys_save_and_system_clipboard(tmp_path, monkeypatch):
    fake = FakeClip("")
    monkeypatch.setattr("codeling.app.clip", fake)
    async with running(tmp_path, Rec()) as (app, pilot, root, d):
        await open_file(app, pilot)
        ed = app.main.ed
        await pilot.press("j", "j", "j", "shift+down", "y")  # lines 4-5 of the sample are both blank
        assert app.register == ["", ""] and fake.text == "\n\n"  # y wrote to the system clipboard, as whole lines
        fake.text = "alpha\nbeta\n"  # something copied in another program
        await pilot.press("p")  # p pastes the SYSTEM clipboard below the highlight
        assert ed.lines[5:7] == ["alpha", "beta"] and ed.modified and "[modified]" in str(app.main.query_one("#vstatus").render())
        fake.text = "top"
        await pilot.press("P")  # P pastes above
        assert ed.lines[ed.row] == "top"
        fake.works = False  # no clipboard tool: p falls back to the in-app register (it mirrors the last clipboard text used)
        await pilot.press("p")
        assert ed.lines[ed.row] == "top" and app.register == ["top"]
        await pilot.press("d")  # d deletes and does not touch the register or the clipboard
        assert app.register == ["top"] and fake.text == "top"
        await pilot.press("i", "tab", "x", "escape")  # Tab inserts spaces while in insert mode
        assert "    x" in "".join(ed.lines)
        await pilot.press("ctrl+s")  # Ctrl+S still works from the editor
        await wait(pilot, lambda: not ed.modified)
        assert "    x" in read(root)
        await pilot.press("f2", "f5")  # F2 / F5 are not swallowed by the editor
        assert app.main.mode == "highlight" and app.main.edit == "insert"


async def test_edit_mode_button_and_history(tmp_path):
    rec = Rec()
    async with running(tmp_path, rec) as (app, pilot, root, d):
        await open_file(app, pilot)
        await pilot.press("shift+tab")  # replace -> insert
        assert app.main.edit == "insert" and app.query_one("#editmode").value == "insert"
        await prompt(app, pilot, "hello")
        await wait(pilot, lambda: rec.tools)
        assert rec.tools == {"insert_after"}
        await pilot.press("f5")  # insert -> delete (works from the prompt too)
        await prompt_typed(app, pilot, "second")
        await wait(pilot, lambda: rec.tools == {"delete_lines"})
        await pilot.press("f5", "f5", "f5", "f5", "f5", "f5")  # delete -> ask -> grep file -> grep codebase -> plan file -> plan codebase -> replace
        p = app.query_one("#prompt")
        await pilot.press(*"draft")
        await pilot.press("up")
        assert p.value == "second"
        await pilot.press("up")
        assert p.value == "hello"
        await pilot.press("down", "down")
        assert p.value == "draft"  # the unfinished text comes back
        p.value = "third"
        await pilot.press("enter")
        await wait(pilot, lambda: rec.tools == {"edit_range"})
        assert p.history == ["hello", "second", "third"]


async def prompt_typed(app, pilot, text):  # the prompt is already focused
    await pilot.press(*text, "enter")


async def test_unoffered_tool_is_blocked(tmp_path):
    root = tmp_path / "proj"
    shutil.copytree("sample_project", root)
    d = Daemon(root, Script("x = 1\n"))  # edit_range is not offered in insert mode
    async with websockets.serve(d.serve, "localhost", 0) as srv, websockets.connect(f"ws://localhost:{srv.sockets[0].getsockname()[1]}") as ws:
        await ws.send(json.dumps(dict(type="prompt", ref="r", path="contacts.py", start=6, end=13, mode="strict", edit="insert", prompt="hi")))
        seen = []
        while True:
            m = json.loads(await asyncio.wait_for(ws.recv(), 30))
            seen.append(m)
            if m["type"] in ("proposal", "no_proposal", "error"):
                break
    assert m["type"] == "no_proposal" and any("BLOCKED" in x.get("text", "") for x in seen)
    assert (root / "contacts.py").read_text() == open("sample_project/contacts.py").read()  # nothing was written


async def test_model_unreachable_message(tmp_path):
    root = tmp_path / "proj"
    shutil.copytree("sample_project", root)
    d = Daemon(root, Model("http://localhost:9"))
    async with websockets.serve(d.serve, "localhost", 0) as srv, websockets.connect(f"ws://localhost:{srv.sockets[0].getsockname()[1]}") as ws:
        await ws.send(json.dumps(dict(type="prompt", ref="r", path="contacts.py", start=6, end=13, mode="strict", prompt="hi")))
        while (m := json.loads(await asyncio.wait_for(ws.recv(), 20)))["type"] in ("stream", "hello"):
            pass
        assert m["type"] == "error" and "Up and Enter" in m["text"] and m["ref"] == "r"


async def test_stale_daemon_warning(tmp_path):
    for stamp, warned in (("oldcode", True), (None, False)):
        async with _stale(tmp_path / str(warned), stamp) as (app, pilot):
            assert any("older code" in str(s.render()) for s in app.main.query("#log Static")) == warned


@asynccontextmanager
async def _stale(tmp_path, stamp):
    root = tmp_path / "proj"
    shutil.copytree("sample_project", root)
    d = Daemon(root, Rec())
    if stamp:
        d.stamp = stamp  # as if the daemon had been started before the code changed
    async with websockets.serve(d.serve, "localhost", 0) as srv:
        app = CodelingApp(f"ws://localhost:{srv.sockets[0].getsockname()[1]}", settings_path=tmp_path / "settings.json")
        app.settings["format"] = "tool"  # these tests drive fake models that call tools
        async with app.run_test(size=(120, 30)) as pilot:
            await pilot.pause(1)
            yield app, pilot


async def test_log_and_popup_survive_bracket_text(tmp_path):
    """Regression: model/tool text with [ ] and quotes used to be parsed as markup and crash the app."""
    async with running(tmp_path, Rec(), size=(120, 40)) as (app, pilot, root, d):
        # the real failing log line: tool arguments cut off at 60 chars leave an unclosed "[" (old code: MarkupError)
        nasty = """tool insert_after(inserts='[{\\'after_text\\': \\'f = open(DB)\\', \\'new_text\\': "print(\\'File ope', path='contacts.py', start='38', end='41')"""
        app.main.log_line(Text(nasty, style="dim"))
        app.main.log_line(Text("[/] [b] [$x] [red]boom[/red]", style="red"))
        p = {"flagged": True, "shrinks": True, "summary": "contacts.py:1-2 -> 1 line(s) [OUTSIDE HINT]", "start": 1, "end": 2, "new_text": "x = 1\n"}
        app.main.path = "contacts.py"
        app.main.apply_text("a = 1\nb = 2\n")
        app.main.suggest(p)
        await pilot.pause(0.5)
        assert any("start='38'" in str(w.render()) for w in app.main.query("#log Static"))
        assert "[OUTSIDE HINT]" in str(app.pane().query_one("#head").render())


async def test_suggestion_is_a_diff_in_the_editor_that_scrolls_and_has_key_shortcuts(tmp_path):
    big = "".join(f"x{i} = {i}\n" for i in range(200))  # a proposal far taller than the screen
    async with running(tmp_path, Script(big), size=(100, 30)) as (app, pilot, root, d):
        await open_file(app, pilot)
        await prompt(app, pilot, "go")
        await wait(pilot, lambda: suggested(app))
        await pilot.pause(0.3)
        wrap, btn = app.main.query_one("#codewrap"), app.main.query_one("#approve")
        assert app.focused.id == "code" and len(app.screen_stack) == 1  # no popup
        assert wrap.max_scroll_y > 50  # the added lines can all be scrolled to
        assert btn.region.bottom <= app.screen.size.height and btn.region.height > 0  # and the buttons are on screen
        shown = screen_text(app)
        assert "1-import json" in shown and "+x199 = 199" in shown and "def save_contact" in shown  # removed line, added lines, and the code around them
        assert read(root) == open("sample_project/contacts.py").read() and not app.main.ed.modified  # nothing is applied yet
        await pilot.press("pagedown", "down")
        await pilot.pause(0.2)
        assert app.main.ed.row > 0 and suggested(app)  # you can look around
        text = app.main.ed.text()
        await pilot.press("d", "i", "x", "ctrl+s")  # but not change anything under the suggestion
        assert app.main.ed.text() == text and app.main.ed.mode == "normal" and suggested(app)
        await pilot.press("space")  # space = tweak
        await pilot.press("q")
        assert suggested(app)
        await pilot.press("tab")  # tab = accept
        await wait(pilot, lambda: "x199 = 199" in read(root))
    async with running(tmp_path / "b", Script("x = 1\n"), size=(100, 30)) as (app, pilot, root, d):
        await open_file(app, pilot)
        await prompt(app, pilot, "go")
        await wait(pilot, lambda: suggested(app))
        await pilot.press("escape")  # esc = reject
        assert not suggested(app) and "+x = 1" not in screen_text(app) and not app.main.query_one("#suggest").display
        assert read(root) == open("sample_project/contacts.py").read()
        assert any("denied" in str(w.render()) for w in app.main.query("#log Static"))


async def test_while_a_suggestion_waits_nothing_can_move_the_text_under_it(tmp_path):
    async with running(tmp_path, Script("x = 1\n")) as (app, pilot, root, d):
        (root / "other.py").write_text("y = 2\n")
        await open_file(app, pilot)
        await prompt(app, pilot, "go")
        await wait(pilot, lambda: suggested(app))
        await app.open_path("other.py")
        app.goto_ref("other.py", 1)
        app.main.toggle_batch()
        app.main.query_one("#prompt").focus()  # Enter would accept, so go to the prompt box directly
        await pilot.press(*"again", "enter")
        await pilot.pause(0.5)
        assert app.main.path == "contacts.py" and suggested(app) and app.main.batch is None and d.model.n == 1
        assert app.focused.value == "again"  # the typed prompt is kept
        await pilot.press("escape", "tab")  # back to the editor, then accept
        await wait(pilot, lambda: read(root).startswith("x = 1\n"))


async def test_enter_does_not_approve_a_malformed_proposal(tmp_path):
    async with running(tmp_path, Script("def save_contact(:\n")) as (app, pilot, root, d):
        await open_file(app, pilot)
        for _ in range(15):
            await pilot.press("down")
        await prompt(app, pilot, "go")
        await wait(pilot, lambda: suggested(app), secs=30)
        await pilot.press("enter", "tab")
        await pilot.pause(0.3)
        assert suggested(app) and read(root) == open("sample_project/contacts.py").read()


async def test_tui_closes_its_socket_when_it_exits(tmp_path, caplog):
    import logging
    caplog.set_level(logging.ERROR)
    async with running(tmp_path, Rec()) as (app, pilot, root, d):
        pass  # leaving the block exits the app
    await asyncio.sleep(1.5)
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR], [r.getMessage() for r in caplog.records]


async def test_settings_slider_sets_the_thinking_budget_and_it_reaches_the_model(tmp_path):
    rec = Rec()
    async with running(tmp_path, rec) as (app, pilot, root, d):
        await open_file(app, pilot)
        await prompt(app, pilot, "one")
        await wait(pilot, lambda: rec.tools)
        assert rec.think == 0  # off by default
        await pilot.press("f7")
        await wait(pilot, lambda: isinstance(app.screen, SettingsScreen))
        slider = app.screen.query_one("#think")
        assert slider.value == 0
        await pilot.press("right")
        assert (slider.value, app.settings["think"]) == (256, 256)
        await pilot.press(*["right"] * 8)  # stops at the last value
        assert slider.value == 4096
        await pilot.press("home")
        assert slider.value == 0 and json.loads((tmp_path / "settings.json").read_text()) == {"think": 0, "attempts": 2, "model": None, "format": "tool", "executor": "local"}  # saved
        await pilot.click("#think", offset=(2 * Slider.W + 1, 0))  # click the third stop
        assert slider.value == 512
        await pilot.press("end", "left")
        assert slider.value == 2048
        await pilot.click("#think", offset=(2 * Slider.W + 1, 0))  # back to 512 for the real check below
        await pilot.press("ctrl+comma")  # the other shortcut closes it again
        await wait(pilot, lambda: not isinstance(app.screen, SettingsScreen))
        await pilot.press("escape")  # focus is on the prompt after the earlier send; Esc returns to the editor
        rec.tools = None
        await prompt(app, pilot, "two")
        await wait(pilot, lambda: rec.tools)
        assert rec.think == 512  # the budget reaches the model
        await pilot.press("f7")
        await pilot.press("escape")  # and Esc closes the menu too
        await wait(pilot, lambda: not isinstance(app.screen, SettingsScreen))


async def test_settings_are_loaded_on_start(tmp_path):
    (tmp_path / "settings.json").write_text('{"think": 512}')
    async with running(tmp_path, Rec()) as (app, pilot, root, d):
        assert app.settings["think"] == 512
        await pilot.press("f7")
        await wait(pilot, lambda: isinstance(app.screen, SettingsScreen))
        assert app.screen.query_one("#think").value == 512
    for name, text, want in [("old_off", '{"think": false}', 0), ("old_on", '{"think": true}', 1024),  # the old on/off switch
                             ("odd", '{"think": 77}', 0), ("bad", "{not json", 0)]:  # unknown value / damaged file: default
        (tmp_path / name).mkdir()
        (tmp_path / name / "settings.json").write_text(text)
        async with running(tmp_path / name, Rec()) as (app, pilot, root, d):
            assert app.settings["think"] == want, name


async def test_shift_j_extends_the_highlight_in_the_tui(tmp_path):
    async with running(tmp_path, Rec()) as (app, pilot, root, d):
        await open_file(app, pilot)
        await pilot.press("J", "J")  # holding shift with j
        assert app.main.ed.sel() == (0, 2)
        await pilot.press("K")
        assert app.main.ed.sel() == (0, 1)


async def test_g_G_and_braces_move_in_the_tui(tmp_path):
    async with running(tmp_path, Rec()) as (app, pilot, root, d):
        await open_file(app, pilot)
        last = len(app.main.ed.lines) - 1
        await pilot.press("G")
        assert app.main.ed.row == last
        await pilot.press("{")  # shift+bracket keys arrive as the characters themselves
        assert app.main.ed.row < last and not app.main.ed.lines[app.main.ed.row].strip()
        await pilot.press("}")
        assert app.main.ed.row == last or not app.main.ed.lines[app.main.ed.row].strip()
        await pilot.press("g")
        assert app.main.ed.row == 0


async def test_plus_button_creates_and_opens_a_file_and_pencil_renames(tmp_path):
    async with running(tmp_path, Rec()) as (app, pilot, root, d):
        await pilot.click("#newfile")
        await wait(pilot, lambda: isinstance(app.screen, NameScreen))
        await pilot.press(*"util", "enter")
        await wait(pilot, lambda: app.main.path == "util.py")  # created, listed and opened
        ol = app.query_one("#files", OptionList)
        names = [str(ol.get_option_at_index(i).prompt) for i in range(ol.option_count)]
        assert (root / "util.py").read_text() == "" and "util.py" in names
        ol.highlighted = names.index("util.py")  # rename the highlighted file
        await pilot.click("#renamefile")
        await wait(pilot, lambda: isinstance(app.screen, NameScreen))
        assert app.screen.query_one(Input).value == "util.py"
        await pilot.press(*"tools", "enter")  # the old name is selected, so typing replaces it
        await wait(pilot, lambda: app.main.path == "tools.py")  # the open file followed the rename
        assert (root / "tools.py").exists() and not (root / "util.py").exists()
        await pilot.click("#newfile")  # Esc cancels
        await wait(pilot, lambda: isinstance(app.screen, NameScreen))
        await pilot.press("x", "escape")
        await wait(pilot, lambda: not isinstance(app.screen, NameScreen))
        assert not (root / "x.py").exists()


async def test_ctrl_o_opens_a_file_with_autocomplete(tmp_path):
    async with running(tmp_path, Rec()) as (app, pilot, root, d):
        (root / "alpha.py").write_text("x = 1\n")
        await app.send(type="files.get")
        await wait(pilot, lambda: app.query_one("#files", OptionList).option_count > 0)
        await pilot.press("ctrl+o")
        await wait(pilot, lambda: isinstance(app.screen, NameScreen))
        await pilot.press("a", "l")
        await wait(pilot, lambda: app.screen.query_one(Input)._suggestion == "alpha.py")
        await pilot.press("right", "enter")  # Right accepts the completion
        await wait(pilot, lambda: app.main.path == "alpha.py")


async def test_palette_offers_new_file_and_rename_file(tmp_path):
    async with running(tmp_path, Rec()) as (app, pilot, root, d):
        titles = {c.title: c for c in app.get_system_commands(app.screen)}
        assert {"New file", "Rename file"} <= set(titles)
        titles["New file"].callback()
        await wait(pilot, lambda: isinstance(app.screen, NameScreen))
        await pilot.press(*"fromcmd", "enter")
        await wait(pilot, lambda: app.main.path == "fromcmd.py")


class Answerer:
    def __init__(self):
        self.tools, self.user = "unset", None

    async def chat(self, messages, tools, think=False, on_delta=None):
        self.tools, self.user = tools, messages[1]["content"]
        return {"content": "It loads the contacts from a JSON file."}


async def test_ask_mode_answers_in_the_log_and_never_proposes(tmp_path):
    m = Answerer()
    async with running(tmp_path, m) as (app, pilot, root, d):
        await open_file(app, pilot)
        label = lambda: app.query_one("#editmode").value
        assert label() == "replace"
        await pilot.press("shift+tab")
        assert label() == "insert"
        for want in ("delete", "ask", "grep_file", "grep_codebase", "plan_file", "plan_codebase", "replace", "insert", "delete", "ask"):
            await pilot.press("f5")
            assert label() == want
        assert app.main.edit == "ask"
        await prompt(app, pilot, "what does this do?")
        await wait(pilot, lambda: app.main.busy_since is None and m.user)
        assert m.tools == [] and "Question: what does this do?" in m.user and "def load_contacts" in m.user  # no tools: it cannot edit
        assert not suggested(app)
        assert any("It loads the contacts" in str(w.render()) for w in app.main.query("#log Static"))
        assert read(root).startswith("import json")  # nothing changed


async def test_log_does_not_jump_to_the_bottom_when_the_user_has_scrolled_up(tmp_path):
    async with running(tmp_path, Rec()) as (app, pilot, root, d):
        pane = app.main
        for i in range(40):
            pane.log_line(Text(f"line {i}"))
        await pilot.pause(0.3)
        log = pane.query_one("#log")
        assert log.scroll_y >= log.max_scroll_y - 1  # at the bottom: new output is followed
        await pane.start_live()
        pane.live.collapsed = False
        await pilot.pause(0.5)  # let the scroll-to-bottom that start_live asks for happen before the user scrolls up
        log.scroll_to(y=0, animate=False)
        await pilot.pause(0.2)
        for _ in range(20):
            pane.live_append("thinking", "more thinking " * 20)
            pane.log_line(Text("another event"))
            await pilot.pause(0.05)  # streamed output arrives over many event-loop turns
        await pilot.pause(0.3)
        assert log.scroll_y == 0  # the user scrolled up to read; nothing dragged the view down


class StubLauncher:
    """Stands in for Launcher: records model switches."""
    def __init__(self):
        self.model, self.procs, self.switched = None, {}, []

    async def start(self):
        return []

    async def switch_model(self, model_id):
        self.switched.append(model_id)
        return [(f"switched to {model_id}", "dim")]

    def stop(self):
        pass


async def test_settings_model_picker_switches_the_model_and_sets_a_fitting_thinking_budget(tmp_path, monkeypatch):
    import codeling.app as appmod
    entries = [dict(id="default", label="Plain model", args=[], thinks=False), dict(id="/m/thinker.gguf", label="Thinking model", args=[], thinks=True)]
    monkeypatch.setattr(appmod, "models", lambda: entries)
    L = StubLauncher()
    app = CodelingApp("ws://localhost:1", settings_path=tmp_path / "s.json", launcher=L)
    async with app.run_test(size=(140, 50)) as pilot:
        await pilot.pause(0.5)
        await pilot.press("f7")
        await wait(pilot, lambda: isinstance(app.screen, SettingsScreen))
        pick = app.screen.query_one("#model")
        assert pick.value == "default"
        await pilot.pause(0.5)
        assert L.switched == []  # merely opening settings must not restart the model server
        pick.value = "/m/thinker.gguf"
        await wait(pilot, lambda: L.switched)
        assert L.switched == ["/m/thinker.gguf"] and app.settings["model"] == "/m/thinker.gguf"
        assert app.settings["think"] == 1024 and app.screen.query_one("#think").value == 1024  # a thinking model starts with thinking on
        assert json.loads((tmp_path / "s.json").read_text())["model"] == "/m/thinker.gguf"
        pick.value = "default"
        await wait(pilot, lambda: len(L.switched) == 2)
        assert app.settings["think"] == 0 and app.screen.query_one("#think").value == 0  # a model without thinking: the budget goes to 0
        assert any("switched to default" in str(w.render()) for w in app.main.query("#log Static"))


def test_format_defaults_to_code_blocks_and_the_settings_file_can_switch_it_back(tmp_path):
    assert CodelingApp("ws://localhost:1", settings_path=tmp_path / "none.json").settings["format"] == "block"
    (tmp_path / "s.json").write_text('{"format": "tool"}')
    assert CodelingApp("ws://localhost:1", settings_path=tmp_path / "s.json").settings["format"] == "tool"


STEPS = [{"file": "contacts.py", "edit": "replace", "symbol": "save_contact", "task": "S1 mark it validated"},
         {"file": "contacts.py", "edit": "insert", "symbol": "find_contact", "task": "S2 add a helper"},
         {"file": "notes.py", "edit": "create", "task": "S3 write VALUE"}]


class Agent:
    """Plays all three roles, told apart by the system prompt: the planner (a plan, then the steps as JSON) and the executor (a tool call)."""
    def __init__(self, steps=STEPS):
        self.steps, self.tasks, self.calls = steps, [], 0

    async def chat(self, messages, tools, think=False, on_delta=None):
        self.calls += 1
        system, user = messages[0]["content"], messages[-1]["content"]
        if "You plan a code change" in system:
            return {"content": "## Goal\nMark things validated."}
        if "You turn a plan into steps" in system:
            return {"content": "```json\n" + json.dumps(self.steps) + "\n```"}
        self.tasks.append(user.rsplit("Task: ", 1)[1])
        if "edit_range" in {t["function"]["name"] for t in tools}:  # a replace: the locked lines again, plus one comment
            code = user.split("```\n", 1)[1].split("\n```", 1)[0]
            call = ("edit_range", {"new_text": code + "\n    # validated\n"})
        else:  # an insert into blank lines
            call = ("insert_after", {"inserts": [{"new_text": "VALUE = 1\n" if "S3" in user else "def helper():\n    return 1\n"}]})
        return {"content": "", "tool_calls": [{"id": "1", "function": {"name": call[0], "arguments": call[1]}}]}


async def plan_and_approve(app, pilot, agent):
    await open_file(app, pilot)
    assert not app.main.query_one("#executor").display  # only shown in plan mode
    app.main.query_one("#editmode").value = "plan_codebase"
    await pilot.pause()
    assert app.main.query_one("#executor").display
    app.main.query_one("#code").focus()
    await highlight_save_contact(app, pilot)
    await prompt(app, pilot, "mark things validated")
    await wait(pilot, lambda: isinstance(app.screen, PlanScreen))
    assert "the planner finds where each part goes" in str(app.screen.query_one("#head").render())
    await pilot.press("enter")  # approve the plan: it becomes steps


def on_step(app, n, total=3):
    return lambda: suggested(app) and app.main.suggestion.label == f"Step {n}/{total}" and len(app.screen_stack) == 1


async def test_agentic_run_goes_through_the_steps_deny_skips_one_and_a_new_file_is_made(tmp_path):
    agent = Agent()
    async with running(tmp_path, agent) as (app, pilot, root, d):
        await plan_and_approve(app, pilot, agent)
        await wait(pilot, on_step(app, 1))
        assert app.main.ed.sel() == (15, 25) and app.query_one("#editmode").value == "replace"  # all of save_contact is highlighted
        assert app.main.query_one("#stoprun").display and "Skip step" in str(app.main.query_one("#deny").label)
        await pilot.press("enter")
        await wait(pilot, on_step(app, 2))
        assert "# validated" in read(root) and app.query_one("#editmode").value == "insert"
        assert app.main.ed.text().count("\n\n\n\n") >= 1 and app.main.ed.modified  # blank lines were opened after find_contact for the new code
        await pilot.press("escape")  # deny: step 2 is skipped, and the lines opened for it go away again
        await wait(pilot, on_step(app, 3))
        assert app.main.path == "notes.py" and (root / "notes.py").exists()
        await pilot.press("enter")
        await wait(pilot, lambda: not app.main.job and (root / "notes.py").read_text() == "VALUE = 1\n")
        assert "def helper" not in read(root) and "return None\n\n\ndef delete_contact" in read(root)  # nothing of step 2 reached the file
        assert agent.tasks == ["S1 mark it validated", "S2 add a helper", "S3 write VALUE"]
        log = " ".join(str(w.render()) for w in app.main.query("#log Static"))
        assert "skipped step 2: denied" in log and "run finished" in log


async def test_stop_ends_the_run_and_lists_what_was_not_done(tmp_path):
    agent = Agent()
    async with running(tmp_path, agent) as (app, pilot, root, d):
        await plan_and_approve(app, pilot, agent)
        await wait(pilot, on_step(app, 1))
        before = agent.calls
        await pilot.press("s")
        await wait(pilot, lambda: not app.main.job and not suggested(app))
        await pilot.pause(0.5)
        assert agent.calls == before and not (root / "notes.py").exists() and "# validated" not in read(root)  # no later step was sent
        log = " ".join(str(w.render()) for w in app.main.query("#log Static"))
        assert "run stopped by you; not done: replace contacts.py" in log and "create notes.py" in log


async def test_an_anchor_that_does_not_resolve_when_its_step_runs_is_skipped_and_plan_mode_wants_a_saved_buffer(tmp_path):
    agent = Agent([{"file": "notes.py", "edit": "create", "task": "S1 make it"}, {"file": "notes.py", "edit": "replace", "symbol": "foo", "task": "S2 change foo"}])
    async with running(tmp_path, agent) as (app, pilot, root, d):
        await open_file(app, pilot)
        app.main.query_one("#editmode").value = "plan_codebase"
        app.main.ed.lines.insert(0, "# unsaved")
        app.main.ed.hi += 1
        await prompt(app, pilot, "plan it")
        await pilot.pause(0.5)
        assert agent.calls == 0 and "Save first" in " ".join(str(w.render()) for w in app.main.query("#log Static"))  # nothing was sent
        app.main.ed.lines.pop(0)
        app.main.ed.hi -= 1
        app.main.query_one("#prompt").value = ""
        app.main.query_one("#code").focus()
        await highlight_save_contact(app, pilot)
        await prompt(app, pilot, "plan it")
        await wait(pilot, lambda: isinstance(app.screen, PlanScreen))
        await pilot.press("enter")
        await wait(pilot, lambda: suggested(app) and app.main.suggestion.label == "Step 1/2")  # notes.py was checked only for existing later: foo is not there yet
        await pilot.press("enter")
        await wait(pilot, lambda: not app.main.job)
        log = " ".join(str(w.render()) for w in app.main.query("#log Static"))
        assert "skipped step 2: symbol 'foo' not found in notes.py" in log and "run finished" in log and agent.tasks == ["S1 make it"]


async def test_ctrl_click_on_a_file_line_in_an_answer_opens_it_there(tmp_path):
    async with running(tmp_path, Answerer()) as (app, pilot, root, d):
        await open_file(app, pilot)  # contacts.py
        text = "It is at contacts_output.py:5 and at contacts.py:8."
        await app.main.receive({"type": "answer", "text": text})
        await pilot.pause(0.2)
        ans = app.main.query(Answer).last()
        x = len(" model: It is at ") + 3  # inside "contacts_output.py:5"
        await pilot.click(ans, offset=(x, 0))  # a plain click does nothing
        await pilot.pause(0.3)
        assert app.main.path == "contacts.py"
        await pilot.click(ans, offset=(x, 0), control=True)
        await wait(pilot, lambda: app.main.path == "contacts_output.py")
        assert app.main.ed.row == 4  # line 5
        await app.main.receive({"type": "answer", "text": text})
        await pilot.pause(0.2)
        ans = app.main.query(Answer).last()
        await pilot.click(ans, offset=(len(" model: It is at contacts_output.py:5 and at ") + 3, 0), control=True)
        await wait(pilot, lambda: app.main.path == "contacts.py")
        assert app.main.ed.row == 7  # line 8


async def test_ctrl_click_will_not_replace_a_file_with_unsaved_changes(tmp_path):
    async with running(tmp_path, Answerer()) as (app, pilot, root, d):
        await open_file(app, pilot)
        await pilot.press("i", "x", "escape")  # an unsaved edit
        assert app.main.ed.modified
        await app.main.receive({"type": "answer", "text": "see contacts_output.py:5"})
        await pilot.pause(0.2)
        await pilot.click(app.main.query(Answer).last(), offset=(len(" model: see ") + 3, 0), control=True)
        await pilot.pause(0.5)
        assert app.main.path == "contacts.py" and app.main.ed.modified
        assert any("Save contacts.py" in str(w.render()) for w in app.main.query("#log Static"))


async def test_bang_runs_a_shell_command_and_logs_its_output(tmp_path):
    async with running(tmp_path, Agent()) as (app, pilot, root, d):
        await open_file(app, pilot)
        await pilot.press("enter")
        app.main.query_one("#prompt").value = "!echo hello-from-shell"
        await pilot.press("enter")
        await wait(pilot, lambda: "hello-from-shell" in " ".join(str(w.render()) for w in app.main.query("#log Static")))
        assert "exit 0" in " ".join(str(w.render()) for w in app.main.query("#log Static"))


async def test_batch_mode_queues_selections_then_one_prompt_goes_to_each_bottom_up(tmp_path):
    from codeling.app import BatchScreen, BatchRunScreen
    agent = Agent()
    async with running(tmp_path, agent) as (app, pilot, root, d):
        await open_file(app, pilot)
        app.main.query_one("#code").focus()
        await pilot.press("f4")
        assert app.main.batch == []
        await pilot.press("down", "down", "shift+down")  # lines 3-4: the DB constant and a blank line
        assert app.main.ed.sel() == (2, 3)
        await pilot.press("enter")
        assert isinstance(app.screen, BatchScreen)
        assert app.screen.query_one(Input).placeholder == "(optional) extra instructions for this selection"
        await pilot.press("i", *"name it helper", "enter")  # the letters i and d are typed into the extras, not taken as keys
        assert app.main.batch[0]["edit"] == "insert" and app.main.batch[0]["extra"] == "name it helper" and app.main.batch[0]["lines"] == (2, 3)
        await pilot.press("down", "enter", "escape")  # cancelled: nothing queued
        assert len(app.main.batch) == 1
        for _ in range(11):
            await pilot.press("down")
        await pilot.press("shift+down", "enter", "r", "enter")  # no extras: Enter on an empty box queues it
        assert len(app.main.batch) == 2 and app.main.batch[1]["edit"] == "replace" and app.main.batch[1]["extra"] == ""
        await pilot.press("f4")
        assert isinstance(app.screen, BatchRunScreen)
        await pilot.press("enter")  # approve: the prompt box takes over
        assert app.focused.id == "prompt" and app.main.batch_ready and not app.main.job
        await pilot.press(*"mark it validated", "enter")
        await wait(pilot, on_step(app, 1, 2))
        assert app.main.ed.sel()[0] > 3 and app.query_one("#editmode").value == "replace"  # the lower one goes first
        await pilot.press("enter")
        await wait(pilot, on_step(app, 2, 2))
        assert app.query_one("#editmode").value == "insert"
        await pilot.press("enter")
        await wait(pilot, lambda: not app.main.job)
        text = read(root)
        assert "# validated" in text and "def helper" in text
        assert agent.tasks == ["mark it validated", "mark it validated\nExtra instructions for this selection: name it helper"]


async def test_leaving_batch_mode_focuses_the_prompt_and_a_batch_step_whose_lines_moved_is_skipped(tmp_path):
    agent = Agent()
    async with running(tmp_path, agent) as (app, pilot, root, d):
        await open_file(app, pilot)
        app.main.query_one("#code").focus()
        await pilot.press("f4", "f4")  # on, then off with nothing queued
        assert app.main.batch is None and app.focused.id == "prompt"
        app.main.query_one("#code").focus()
        await pilot.press("f4")
        await highlight_save_contact(app, pilot)
        await pilot.press("enter", "r", "enter")
        app.main.ed.lines.insert(0, "# shifted")  # the file changed under the queue
        app.main.ed.mark_saved()
        await pilot.press("f4", "enter", *"mark it validated", "enter")
        await wait(pilot, lambda: not app.main.job)
        log = " ".join(str(w.render()) for w in app.main.query("#log Static"))
        assert "the lines changed since they were queued" in log and agent.tasks == []


async def test_select_manually_after_a_plan_enters_batch_mode_with_the_plan_as_context(tmp_path):
    agent = Agent()
    async with running(tmp_path, agent) as (app, pilot, root, d):
        await open_file(app, pilot)
        app.main.query_one("#editmode").value = "plan_codebase"
        await pilot.pause()
        app.main.query_one("#code").focus()
        await highlight_save_contact(app, pilot)
        await prompt(app, pilot, "mark things validated")
        await wait(pilot, lambda: isinstance(app.screen, PlanScreen))
        assert [b.label for b in app.screen.query(Button)][-1] == "Select manually (M)"
        await pilot.press("m")
        await wait(pilot, lambda: app.main.batch == [])
        assert d.plan.startswith("## Goal") and app.query_one("#executor").display  # the daemon holds the approved plan
        app.main.query_one("#code").focus()
        app.main.ed.set_cursor(15)  # the plan's own highlight is still there: pick save_contact again by hand
        app.main.ed.set_cursor(16, extend=True)
        await pilot.press("enter", "r", "enter", "f4", "enter")
        assert app.focused.id == "prompt" and app.focused.value == "Carry out the approved plan for this selection."
        await pilot.press("enter")
        await wait(pilot, on_step(app, 1, 1))
        assert app.main.job["plan"]
        await pilot.press("enter")
        await wait(pilot, lambda: not app.main.job)
        assert "# validated" in read(root) and agent.tasks == ["Carry out the approved plan for this selection."]


PHONE = (45, 24)


async def tap(pilot, text):
    """Tap where `text` is drawn on the screen; fails when it is not visible."""
    await pilot.pause(0.2)
    for y, strip in enumerate(pilot.app.screen._compositor.render_strips(pilot.app.size)):
        if (x := strip.text.find(text)) >= 0:
            await pilot.click(offset=(x + 1, y))
            return await pilot.pause(0.2)
    raise AssertionError(f"{text!r} is not on the screen")


def on_screen(app, *ids):
    return all((w := app.screen.query_one(i)).region.area and app.screen.region.contains_region(w.region) for i in ids)


async def test_phone_layout_swaps_the_sidebar_and_footer_for_a_tap_bar(tmp_path):
    async with running(tmp_path, Rec(), size=(38, 20)) as (app, pilot, root, d):
        assert not app.query_one("#side").display and not app.query_one("Footer").display
        assert app.query_one("#prompt").size.width > 25
        bar = list(app.query("#tapbar Button"))
        assert len(bar) == 6 and all(app.screen.region.contains_region(b.region) for b in bar)
        await tap(pilot, "Strict")
        assert app.main.mode == "highlight"
        await tap(pilot, "Open")
        await pilot.press(*"contacts.py", "enter")
        await wait(pilot, lambda: app.main.path == "contacts.py")
        assert app.focused.id == "code"
        await pilot.resize_terminal(140, 50)
        await wait(pilot, lambda: app.query_one("#side").display)
        assert app.query_one("Footer").display and not app.query_one("#tapbar").display and app.query_one("#log").outer_size.height == 10


async def test_phone_running_model_can_be_stopped_by_tapping(tmp_path):
    async with running(tmp_path, Hang(), size=PHONE) as (app, pilot, root, d):
        await app.open_path("contacts.py")
        await wait(pilot, lambda: app.main.path)
        await prompt(app, pilot, "go")
        await wait(pilot, lambda: d.tasks)
        await pilot.pause(0.2)
        app.query_one("#executor").display = True  # the fullest the row gets: a plan is running
        await pilot.pause(0.2)
        assert on_screen(app, "#prompt", "#stop", "#force", "#editmode", "#executor")
        await pilot.click("#stop")
        await wait(pilot, lambda: app.main.busy_since is None)


async def test_phone_suggestion_shows_every_button(tmp_path):
    async with running(tmp_path, Rec(), size=PHONE) as (app, pilot, root, d):
        app.main.path = "a.py"
        app.main.apply_text("y = 1\n")
        app.main.job = dict(steps=[{}, {}, {}, {}, {}], i=1, wait=None, opened=None)
        app.main.suggest({"start": 1, "end": 1, "new_text": "x = 1\n" * 60, "summary": "s"})
        app.main.job = None
        await pilot.pause(0.3)
        assert on_screen(app, "#approve", "#tweak_btn", "#deny", "#stoprun")
        await pilot.click("#deny")
        assert not suggested(app)


async def test_phone_popups_work_without_keys(tmp_path):
    async with running(tmp_path, Rec(), size=PHONE) as (app, pilot, root, d):
        got = []
        app.push_screen(BatchScreen("a.py", 0, 1, "x = 1"), got.append)
        await tap(pilot, "delete them")
        assert got == [("delete", "")]
        app.push_screen(NameScreen("New file"), got.append)
        await tap(pilot, "Cancel (Esc)")
        assert got[1] is None
        await tap(pilot, "Settings")
        slider = app.screen.query_one("#think", Slider)
        slider.scroll_visible(animate=False)
        await tap(pilot, "4096")
        assert slider.value == 4096
        app.screen.query_one("#settings").scroll_home(animate=False)
        await tap(pilot, "Close (Esc)")
        assert not isinstance(app.screen, SettingsScreen)
        await tap(pilot, "Settings")  # Close is in view right after opening
        await tap(pilot, "Close (Esc)")
        assert not isinstance(app.screen, SettingsScreen)


async def test_phone_view_follows_the_cursor_along_a_long_line(tmp_path):
    async with running(tmp_path, Rec(), size=PHONE) as (app, pilot, root, d):
        app.main.apply_text("x = '" + "a" * 100 + "END'\ny = 1\n")
        wrap = app.main.query_one("#codewrap")
        app.main.query_one("#code").focus()
        app.main.ed.col = 108
        app.main.redraw()
        await wait(pilot, lambda: wrap.scroll_x > 0)
        await tap(pilot, "END")  # visible, and a tap in the scrolled view lands on the right character
        assert app.main.ed.lines[0][app.main.ed.col] == "N"
        app.main.ed.set_cursor(1, 0)
        app.main.redraw()
        await wait(pilot, lambda: wrap.scroll_x == 0)
