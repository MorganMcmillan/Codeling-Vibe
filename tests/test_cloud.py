import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from types import SimpleNamespace as NS

import pytest

import codeling.app as appmod
import codeling.cloud as cloud
from codeling.app import CodelingApp, KeyScreen, SettingsScreen
from codeling.cloud import CloudModel, check_key, load_key, save_key, to_claude
from codeling.daemon import Daemon
from tests.test_app import StubLauncher, wait


@pytest.fixture
def keyfile(tmp_path, monkeypatch):
    monkeypatch.setattr(cloud, "KEY_FILE", tmp_path / "cfg/anthropic_key")
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    return cloud.KEY_FILE


def test_key_is_stored_privately_outside_settings_and_env_is_the_fallback(keyfile, monkeypatch):
    assert load_key() == ""
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-env")
    assert load_key() == "sk-ant-env"
    save_key("  sk-ant-file \n")
    assert load_key() == "sk-ant-file" and oct(keyfile.stat().st_mode & 0o777) == "0o600"


def test_history_is_flattened_for_claude():
    system, msgs = to_claude([{"role": "system", "content": "/no_think Be brief."}, {"role": "user", "content": "hi"},
                              {"role": "assistant", "content": "", "tool_calls": [{"id": "1", "type": "function", "function": {"name": "edit_range", "arguments": "{}"}}]},
                              {"role": "user", "content": "Tool result: ok"}])
    assert system == "Be brief." and [m["role"] for m in msgs] == ["user", "assistant", "user"]
    assert "edit_range" in msgs[1]["content"]


class FakeStream:
    def __init__(self, events, final):
        self.events, self.final = events, final

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        pass

    async def __aiter__(self):
        for e in self.events:
            yield e

    async def get_final_message(self):
        return self.final


def delta(kind, **kw):
    return NS(type="content_block_delta", delta=NS(type=kind, **kw))


async def test_chat_returns_the_local_models_shape_and_never_sends_sampling_or_budget_params():
    seen = {}
    m = CloudModel("sk-ant-x")
    final = NS(stop_reason="end_turn", content=[NS(type="text")])
    m.client = NS(messages=NS(stream=lambda **kw: seen.update(kw) or FakeStream([delta("thinking_delta", thinking="hm"), delta("text_delta", text="```python\nx=1\n```")], final)))
    got = []

    async def on_delta(kind, text):
        got.append((kind, text))

    r = await m.chat([{"role": "system", "content": "s"}, {"role": "user", "content": "u"}], [], think=1024, on_delta=on_delta)
    assert r == {"role": "assistant", "content": "```python\nx=1\n```", "_finish": "end_turn", "reasoning_content": "hm"}
    assert got == [("thinking", "hm"), ("content", "```python\nx=1\n```")]
    assert seen["model"] == "claude-haiku-5-5" and seen["thinking"]["type"] == "adaptive" and not {"temperature", "tools"} & set(seen)
    await m.chat([{"role": "user", "content": "u"}], [], think=0)
    assert seen["thinking"] == {"type": "disabled"} and seen["output_config"] == {"effort": "low"}


async def test_chat_reports_tool_calls_and_stops_when_the_user_forces_output():
    m = CloudModel("sk-ant-x")
    tool = NS(type="tool_use", id="t1", name="edit_range", input={"new_text": "x"})
    m.client = NS(messages=NS(stream=lambda **kw: FakeStream([], NS(stop_reason="tool_use", content=[tool]))))
    r = await m.chat([{"role": "user", "content": "u"}], [{"type": "function", "function": {"name": "edit_range", "description": "d", "parameters": {}}}])
    assert r["tool_calls"] == [{"id": "t1", "type": "function", "function": {"name": "edit_range", "arguments": '{"new_text": "x"}'}}]
    m.client = NS(messages=NS(stream=lambda **kw: FakeStream([delta("thinking_delta", thinking="a"), delta("thinking_delta", thinking="b")], None)))

    async def force(kind, text):
        return True

    r = await m.chat([{"role": "user", "content": "u"}], [], think=1024, on_delta=force)
    assert r["_finish"] == "thinking_limit" and r["reasoning_content"] == "a"


def fake_api(status):
    class H(BaseHTTPRequestHandler):
        def do_GET(self):
            body = json.dumps({"type": "error", "error": {"type": "authentication_error", "message": "invalid x-api-key"}} if status == 401 else {"id": "claude-haiku-5-5", "type": "model", "display_name": "H", "created_at": "2026-01-01T00:00:00Z"}).encode()
            self.send_response(status)
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        log_message = lambda *a: None
    srv = HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


async def test_check_key_tells_a_refused_key_from_a_good_one_and_from_no_network():
    for status, want in ((401, "invalid"), (200, None)):
        srv = fake_api(status)
        assert await check_key("sk-ant-x", base_url=f"http://127.0.0.1:{srv.server_port}") == want
        srv.shutdown()
    assert await check_key("sk-ant-x", base_url="http://127.0.0.1:1") == "unreachable"
    assert await check_key("  ") == "invalid"


async def test_daemon_switches_between_the_local_and_the_cloud_model(tmp_path):
    local, sent = object(), []

    async def send(**m):
        sent.append(m)

    d = Daemon(tmp_path, local)
    await d.handle({"type": "model.use", "cloud": "claude-haiku-5-5", "key": "sk-ant-x"}, send)
    assert isinstance(d.model, CloudModel)
    await d.handle({"type": "model.use", "cloud": None, "key": None}, send)
    assert d.model is local


def cloud_app(tmp_path, monkeypatch, check):
    entries = [dict(id="default", label="Plain model", args=[], thinks=False), *cloud.CLOUD_MODELS]
    monkeypatch.setattr(appmod, "models", lambda: entries)
    monkeypatch.setattr(appmod, "check_key", check)
    return StubLauncher(), tmp_path / "s.json"


async def test_picking_the_cloud_model_without_a_key_asks_for_it_and_cancelling_keeps_the_old_model(tmp_path, monkeypatch, keyfile):
    async def check(key, **kw):
        return None if key == "sk-ant-good" else "invalid"
    L, sp = cloud_app(tmp_path, monkeypatch, check)
    app = CodelingApp("ws://localhost:1", settings_path=sp, launcher=L)
    async with app.run_test(size=(140, 50)) as pilot:
        await pilot.pause(0.5)
        await pilot.press("f7")
        await wait(pilot, lambda: isinstance(app.screen, SettingsScreen))
        settings = app.screen
        settings.query_one("#model").value = "claude-haiku-5-5"
        await wait(pilot, lambda: isinstance(app.screen, KeyScreen))
        await pilot.press(*"bad", "enter")  # refused: the popup stays, nothing is saved
        await pilot.pause(0.3)
        assert isinstance(app.screen, KeyScreen) and not keyfile.exists() and app.settings["model"] is None
        await pilot.press("escape")
        await wait(pilot, lambda: app.screen is settings)
        assert settings.query_one("#model").value == "default" and L.switched == [] and app.settings["model"] is None
        settings.query_one("#model").value = "claude-haiku-5-5"
        await wait(pilot, lambda: isinstance(app.screen, KeyScreen))
        app.screen.query_one("#key").value = "sk-ant-good"
        await pilot.press("enter")
        await wait(pilot, lambda: L.switched)
        assert L.switched == ["claude-haiku-5-5"] and app.settings["model"] == "claude-haiku-5-5" and load_key() == "sk-ant-good"
        assert "sk-ant-good" not in sp.read_text()  # the key never goes into settings.json


async def test_a_saved_working_key_means_no_popup(tmp_path, monkeypatch, keyfile):
    async def check(key, **kw):
        return None
    save_key("sk-ant-good")
    L, sp = cloud_app(tmp_path, monkeypatch, check)
    app = CodelingApp("ws://localhost:1", settings_path=sp, launcher=L)
    async with app.run_test(size=(140, 50)) as pilot:
        await pilot.pause(0.5)
        await pilot.press("f7")
        await wait(pilot, lambda: isinstance(app.screen, SettingsScreen))
        app.screen.query_one("#model").value = "claude-haiku-5-5"
        await wait(pilot, lambda: L.switched)
        assert isinstance(app.screen, SettingsScreen) and app.settings["model"] == "claude-haiku-5-5"


async def test_slash_question_n_and_N_search_through_a_popup(tmp_path):
    from codeling.app import SearchScreen
    from tests.test_app import Rec, open_file, running
    async with running(tmp_path, Rec()) as (app, pilot, root, d):
        await open_file(app, pilot)
        ed = app.main.ed
        ed.lines[:] = ["a", "foo", "b", "foo", "c"]
        ed.hi = 4
        ed.set_cursor(0)
        await pilot.press("/")
        await wait(pilot, lambda: isinstance(app.screen, SearchScreen))
        await pilot.press(*"foo", "enter")
        await wait(pilot, lambda: ed.row == 1)
        await pilot.press("n")
        assert ed.row == 3
        await pilot.press("N")
        assert ed.row == 1  # N goes the opposite way
        await pilot.press("N")
        assert ed.row == 3  # and again: N never turns into n
        await pilot.press("N")
        assert ed.row == 1
        await pilot.press("?")
        await wait(pilot, lambda: isinstance(app.screen, SearchScreen))
        await pilot.press("enter")  # empty: repeat the last pattern, now upward (wraps to the last match)
        await wait(pilot, lambda: ed.row == 3)
        await pilot.press("n")  # n continues upward after ?
        assert ed.row == 1


async def test_cursor_stays_on_screen_with_a_margin_and_z_commands_align_it(tmp_path):
    from tests.test_app import Rec, open_file, running
    async with running(tmp_path, Rec()) as (app, pilot, root, d):
        await open_file(app, pilot)
        ed, wrap = app.main.ed, app.query_one("#codewrap")
        ed.lines[:] = [f"line {i}" for i in range(100)]
        ed.hi = 99
        ed.set_cursor(0)
        app.main.redraw()
        await pilot.pause()
        h = wrap.size.height
        assert h > 8

        def seen():
            return wrap.scroll_y <= ed.row <= wrap.scroll_y + h - 1

        for _ in range(h + 5):  # walking down: the cursor never leaves, and keeps 3 rows below it
            await pilot.press("j")
            await pilot.pause()
            assert seen() and (ed.row <= wrap.scroll_y + h - 4 or wrap.scroll_y == wrap.max_scroll_y)
        for _ in range(h + 5):  # walking back up: 3 rows above it
            await pilot.press("k")
            await pilot.pause()
            assert seen() and (ed.row >= wrap.scroll_y + 3 or wrap.scroll_y == 0)
        ed.set_cursor(50)
        for keys, top in (("zt", 50), ("zz", 50 - h // 2), ("zb", 50 - h + 1)):
            await pilot.press(*keys)
            await pilot.pause()
            assert wrap.scroll_y == top, keys
        await pilot.press("z", "j")  # z then something else is not a command, and j still moves
        assert ed.row == 51


async def test_far_jumps_keep_the_cursor_on_screen(tmp_path):
    from tests.test_app import Rec, open_file, running
    async with running(tmp_path, Rec()) as (app, pilot, root, d):
        await open_file(app, pilot)
        ed, wrap = app.main.ed, app.query_one("#codewrap")
        ed.lines[:] = [f"line {i}" for i in range(300)]
        ed.hi = 299
        ed.set_cursor(0)
        app.main.redraw()
        await pilot.pause()
        for keys, row in (("G", 299), ("g", 0), ("G", 299)):
            await pilot.press(keys)
            await pilot.pause()
            await pilot.pause()
            assert ed.row == row and wrap.scroll_y <= row <= wrap.scroll_y + wrap.size.height - 1, (keys, wrap.scroll_y, wrap.max_scroll_y)


async def test_long_lines_do_not_fold_so_G_lands_on_the_cursor(tmp_path):
    from tests.test_app import Rec, open_file, running
    async with running(tmp_path, Rec()) as (app, pilot, root, d):
        await open_file(app, pilot)
        app.main.apply_text("".join(f"{i} " + "x" * 300 + "\n" for i in range(200)))
        wrap = app.query_one("#codewrap")
        await pilot.pause()
        assert app.query_one("#code").size.height <= 201  # one screen row per line (plus the trailing newline)
        await pilot.press("G")
        await pilot.pause()
        assert wrap.scroll_y <= 199 <= wrap.scroll_y + wrap.size.height - 1


async def test_python_files_are_colored_and_other_files_are_not(tmp_path):
    from tests.test_app import Rec, open_file, running
    async with running(tmp_path, Rec()) as (app, pilot, root, d):
        await open_file(app, pilot)
        code = app.query_one("#code")
        app.main.ed.lines[:] = ["def f():", "    return 'x'  # hi", ""]
        app.main.ed.hi = 2
        app.main.redraw()
        assert code.colors("a.py", app.main.ed.lines) and any(r.style for r in code.colors("a.py", app.main.ed.lines)[0].spans)
        assert code.colors("a.txt", app.main.ed.lines) is None
        app.main.ed.set_cursor(2)
        app.main.redraw()  # the cursor on an empty last line must still draw


async def test_f10_copies_the_models_last_answer(tmp_path, monkeypatch):
    from codeling import clip
    from tests.test_app import Rec, open_file, running
    got = []
    monkeypatch.setattr(clip, "copy", lambda t: got.append(t) or True)
    async with running(tmp_path, Rec()) as (app, pilot, root, d):
        await open_file(app, pilot)
        await pilot.press("f10")
        assert got == []  # nothing yet
        await app.main.receive({"type": "answer", "text": "It loads contacts."})
        await pilot.press("f10")
        assert got == ["It loads contacts."]


async def test_clicking_model_label_copies_that_answer(tmp_path, monkeypatch):
    from codeling import clip
    from codeling.app import Answer
    from tests.test_app import Rec, open_file, running
    got = []
    monkeypatch.setattr(clip, "copy", lambda t: got.append(t) or True)
    async with running(tmp_path, Rec()) as (app, pilot, root, d):
        await open_file(app, pilot)
        await app.main.receive({"type": "answer", "text": "first"})
        await app.main.receive({"type": "answer", "text": "second"})
        await pilot.pause()
        first = list(app.query(Answer))[0]
        await pilot.click(first, offset=(3, 0))
        await pilot.pause()
        assert got == ["first"]
