import base64
import re

from textual.drivers.headless_driver import HeadlessDriver

from codeling import herdr
from codeling.app import EditorScreen, ProposalScreen
from tests.test_app import DEF, DOC, LOAD, Hang, Script, highlight_save_contact, open_file, prompt, running, wait


def record(monkeypatch):
    """The status reports the app writes to its terminal, as they come."""
    got = []
    monkeypatch.setattr(HeadlessDriver, "write", lambda self, data: got.extend(re.findall(r"\x1b]7501;(.*?)\x1b\\", data)))
    return got


def test_inside_only_in_a_herdr_terminal(monkeypatch):
    monkeypatch.delenv("HC_TERMINAL_ID", raising=False)
    assert not herdr.inside()
    monkeypatch.setenv("HC_TERMINAL_ID", "t2")
    assert herdr.inside()


async def test_edit_flow_reports_each_state_once_and_clears_on_exit(tmp_path, monkeypatch):
    got = record(monkeypatch)
    async with running(tmp_path, Script(DEF + DOC("Add.") + LOAD), in_herdr=True) as (app, pilot, root, d):
        assert got == ["state=idle:app=codeling"]
        await open_file(app, pilot)
        await highlight_save_contact(app, pilot)
        await prompt(app, pilot)
        await wait(pilot, lambda: "blocked" in got[-1])
        msg = base64.b64encode(b"Proposed edit to contacts.py").decode()
        assert got[-1] == f"state=blocked:app=codeling:kind=permission:msg={msg}"
        await pilot.press("enter")
        await wait(pilot, lambda: "idle" in got[-1])
    assert got[-1] == "state=clear:app=codeling" and all(a != b for a, b in zip(got, got[1:]))


async def test_a_turn_that_ends_without_a_proposal_is_done_and_nothing_is_written_outside_herdr(tmp_path, monkeypatch):
    got = record(monkeypatch)
    async with running(tmp_path, Hang(), in_herdr=True) as (app, pilot, root, d):
        await app.main.start_live()
        await wait(pilot, lambda: "working" in got[-1])
        app.main.end_live()
        await wait(pilot, lambda: "done" in got[-1])
    got.clear()
    async with running(tmp_path / "two", Hang()) as (app, pilot, root, d):
        pass
    assert got == []


async def test_model_running_inside_a_tweak_and_a_run_between_steps_are_working(tmp_path):
    async with running(tmp_path, Script(DEF + DOC("Add.") + LOAD)) as (app, pilot, root, d):
        await open_file(app, pilot)
        await highlight_save_contact(app, pilot)
        await prompt(app, pilot)
        await wait(pilot, lambda: isinstance(app.screen, ProposalScreen))
        await pilot.click("#tweak_btn")
        await wait(pilot, lambda: isinstance(app.screen, EditorScreen))
        assert app.agent_state()[0] == "blocked"  # editing the proposal by hand: it still waits for you
        d.model = Hang()
        await pilot.press("enter", "x", "enter")
        await wait(pilot, lambda: app.agent_state()[0] == "working")
    async with running(tmp_path / "two", Hang()) as (app, pilot, root, d):
        app.main.job = dict(steps=[], i=0, wait="file", opened=None)
        assert app.agent_state() == ("working", "")


async def test_a_run_whose_steps_are_all_skipped_ends_idle(tmp_path):
    async with running(tmp_path, Hang()) as (app, pilot, root, d):
        await open_file(app, pilot)
        await app.main.start_live()  # the step finder is running
        app.main.job_cfg = ("local", None)
        await app.main.receive({"type": "steps", "steps": [{"file": "contacts.py", "edit": "replace", "symbol": "nope", "task": "x"}]})
        assert app.main.job is None and app.agent_state() == ("idle", "")
