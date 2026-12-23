import asyncio
import time

from codeling import herdr
from codeling.app import EditorScreen, ProposalScreen
from tests.test_app import DEF, DOC, LOAD, Hang, Script, highlight_save_contact, open_file, prompt, running, wait


def fake(tmp_path, body='echo "$@" >> "$0.log"'):
    """A stand-in for the herdr binary; by default it records its arguments."""
    exe = tmp_path / "herdr"
    exe.write_text(f"#!/bin/sh\n{body}\n")
    exe.chmod(0o755)
    return herdr.Herdr(str(exe), "w1:p1")


def calls(tmp_path):
    log = tmp_path / "herdr.log"
    return log.read_text().splitlines() if log.exists() else []


def states(tmp_path):
    return [c.split(" --state ")[1].split()[0] if " --state " in c else c.split()[1] for c in calls(tmp_path)]


def test_from_env_only_inside_a_herdr_pane(monkeypatch):
    for k in ("HERDR_ENV", "HERDR_BIN_PATH", "HERDR_PANE_ID"):
        monkeypatch.delenv(k, raising=False)
    assert herdr.from_env() is None
    monkeypatch.setenv("HERDR_BIN_PATH", "/bin/herdr")
    monkeypatch.setenv("HERDR_PANE_ID", "w1:p1")
    assert herdr.from_env() is None
    monkeypatch.setenv("HERDR_ENV", "1")
    assert herdr.from_env().pane == "w1:p1"


async def test_edit_flow_reports_idle_working_blocked_idle_then_releases(tmp_path):
    async with running(tmp_path, Script(DEF + DOC("Add.") + LOAD), herdr=fake(tmp_path)) as (app, pilot, root, d):
        await open_file(app, pilot)
        await wait(pilot, lambda: states(tmp_path) == ["idle"])
        await highlight_save_contact(app, pilot)
        await prompt(app, pilot)
        await wait(pilot, lambda: "blocked" in states(tmp_path))
        assert app.agent_state() == ("blocked", "Proposed edit to contacts.py")
        await pilot.press("enter")
        await wait(pilot, lambda: states(tmp_path)[-1] == "idle")
    got = calls(tmp_path)
    assert got[0].startswith("pane report-agent w1:p1 --source codeling --agent codeling --state idle --seq ")
    assert "--message Proposed edit to contacts.py" in next(c for c in got if "blocked" in c)
    assert got[-1].startswith("pane release-agent w1:p1 --source codeling --agent codeling --seq ")
    seqs = [int(c.rsplit(" ", 1)[1]) for c in got]
    assert seqs == sorted(set(seqs))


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


async def test_a_missing_or_hanging_herdr_does_not_hurt(tmp_path, monkeypatch):
    await herdr.Herdr(str(tmp_path / "gone"), "w1:p1").report("idle")
    monkeypatch.setattr(herdr, "TIMEOUT", 0.2)
    start = time.monotonic()
    await asyncio.wait_for(fake(tmp_path, "exec sleep 30").release(), 5)
    assert time.monotonic() - start < 3
