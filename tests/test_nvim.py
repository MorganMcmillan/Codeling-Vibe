"""The Neovim plugin, end to end: a real headless nvim, the bridge, a real daemon, a fake model."""
import asyncio
import json
import shutil
import subprocess
from pathlib import Path

import pytest

from tests.test_daemon import Fixed, session

REPO = Path(__file__).resolve().parent.parent
pytestmark = pytest.mark.skipif(not shutil.which("nvim"), reason="nvim is not installed")

NEW = "def load_contacts():\n    return []\n"
HELPERS = """
local function find(pat) for _, b in ipairs(vim.api.nvim_list_bufs()) do if vim.api.nvim_buf_get_name(b):match(pat) then return b end end end
local function wait(what, f) assert(vim.wait(20000, f, 50), "timed out waiting for " .. what) end
"""


async def nvim(tmp_path, d, srv, root, body):
    """Runs `body` (Lua) in headless nvim, started inside the project, connected to the daemon `d`. Returns (exit code, stderr)."""
    settings = tmp_path / "settings.json"
    settings.write_text(json.dumps({"format": "tool"}))
    port = srv.sockets[0].getsockname()[1]
    script = tmp_path / "t.lua"
    script.write_text(f"""
vim.opt.rtp:append("{REPO}/nvim")
vim.cmd("runtime plugin/codeling.lua")
require("codeling").setup{{port = {port}, connect = true, settings = "{settings}"}}
vim.cmd("cd {root}")
{HELPERS}
local ok, err = pcall(function()
{body}
end)
if not ok then io.stderr:write(tostring(err) .. "\\n") vim.cmd("cquit 1") end
vim.cmd("qa!")
""")
    log = (tmp_path / "nvim.out").open("w+")
    p = await asyncio.create_subprocess_exec("nvim", "--headless", "--clean", "-c", f"luafile {script}", stderr=log, stdout=log, stdin=asyncio.subprocess.DEVNULL)
    try:
        await asyncio.wait_for(p.wait(), 40)
    except asyncio.TimeoutError:
        p.kill()
        await p.wait()
        log.seek(0)
        return -9, "nvim hung: " + log.read()
    log.seek(0)
    return p.returncode, log.read()


def git_init(root):
    for c in (["init", "-q"], ["config", "user.name", "t"], ["config", "user.email", "t@t"], ["add", "."], ["commit", "-qm", "init"]):
        subprocess.run(["git", "-C", str(root), *c], check=True, capture_output=True)


async def test_writing_a_proposal_accepts_it_and_commits(tmp_path):
    root, d, srv, ws = await session(tmp_path, Fixed("edit_range", {"new_text": NEW}))
    git_init(root)
    code, out = await nvim(tmp_path, d, srv, root, """
vim.cmd("edit contacts.py")
vim.cmd("6,13CodelingReplace x")
wait("a proposal", function() return find("codeling://proposal") end)
assert(vim.api.nvim_get_current_buf() == find("codeling://proposal"))
vim.cmd("write")
wait("the proposal to close", function() return not find("codeling://proposal") end)
wait("the source to reload", function() return vim.fn.bufnr("contacts.py") > 0 and table.concat(vim.api.nvim_buf_get_lines(vim.fn.bufnr("contacts.py"), 0, -1, false), "\\n"):find("return %[%]") end)
""")
    assert code == 0, out
    assert NEW in (root / "contacts.py").read_text()
    log = subprocess.run(["git", "-C", str(root), "log", "--oneline", "codeling/scratch"], capture_output=True, text=True).stdout
    assert "codeling:" in log
    srv.close()


async def test_closing_a_proposal_without_writing_rejects_it(tmp_path):
    root, d, srv, ws = await session(tmp_path, Fixed("edit_range", {"new_text": NEW}))
    before = (root / "contacts.py").read_text()
    code, out = await nvim(tmp_path, d, srv, root, """
vim.cmd("edit contacts.py")
vim.cmd("6,13CodelingReplace x")
wait("a proposal", function() return find("codeling://proposal") end)
vim.cmd("quit")
wait("the proposal to go", function() return not find("codeling://proposal") and not find("codeling://original") end)
""")
    assert code == 0, out
    assert (root / "contacts.py").read_text() == before
    srv.close()


async def test_a_hand_edit_of_the_proposal_is_what_gets_saved(tmp_path):
    root, d, srv, ws = await session(tmp_path, Fixed("edit_range", {"new_text": NEW}))
    code, out = await nvim(tmp_path, d, srv, root, """
vim.cmd("edit contacts.py")
vim.cmd("6,13CodelingReplace x")
wait("a proposal", function() return find("codeling://proposal") end)
vim.api.nvim_buf_set_lines(0, 1, 2, false, {"    return ['tweaked']"})
vim.cmd("write")
wait("the proposal to close", function() return not find("codeling://proposal") end)
""")
    assert code == 0, out
    assert "return ['tweaked']" in (root / "contacts.py").read_text()
    srv.close()


async def test_ask_opens_an_answer_buffer(tmp_path):
    class Answer:
        async def chat(self, messages, tools, think=False, on_delta=None):
            return {"content": "It returns [] when the file is missing."}

    root, d, srv, ws = await session(tmp_path, Answer())
    before = (root / "contacts.py").read_text()
    code, out = await nvim(tmp_path, d, srv, root, """
vim.cmd("edit contacts.py")
vim.cmd("6,13CodelingAsk what happens on error?")
wait("an answer", function() return find("codeling://answer") end)
assert(vim.api.nvim_buf_get_lines(find("codeling://answer"), 0, 1, false)[1]:find("returns %[%]"))
""")
    assert code == 0, out
    assert (root / "contacts.py").read_text() == before
    srv.close()


async def test_a_plan_is_approved_by_writing_it_and_its_steps_run_one_proposal_each(tmp_path):
    class Script:
        def __init__(self, *replies):
            self.replies = list(replies)

        async def chat(self, messages, tools, think=False, on_delta=None):
            return self.replies.pop(0) if self.replies else {"content": "done"}

    steps = [{"file": "contacts.py", "edit": "replace", "symbol": "load_contacts", "task": "return an empty list"}]
    model = Script({"content": "# Plan\n\n## Goal\nReturn an empty list.\n"}, {"content": "```json\n" + json.dumps(steps) + "\n```"},
                   {"content": "", "tool_calls": [{"id": "1", "function": {"name": "edit_range", "arguments": {"new_text": NEW}}}]})
    root, d, srv, ws = await session(tmp_path, model)
    code, out = await nvim(tmp_path, d, srv, root, """
vim.cmd("edit contacts.py")
vim.cmd("6,13CodelingPlanFile return an empty list")
wait("a plan", function() return vim.api.nvim_buf_get_name(0):find("plan%-1.md") end)
vim.cmd("write")
wait("the step's proposal", function() return find("codeling://proposal") end)
vim.cmd("write")
wait("the proposal to close", function() return not find("codeling://proposal") end)
""")
    assert code == 0, out
    assert NEW in (root / "contacts.py").read_text()
    srv.close()


async def test_set_model_saves_the_choice_and_fits_the_thinking_budget(tmp_path):
    root, d, srv, ws = await session(tmp_path, Fixed("edit_range", {"new_text": NEW}))
    code, out = await nvim(tmp_path, d, srv, root, """
vim.cmd("CodelingSetModel default")
wait("the setting", function() return table.concat(vim.fn.readfile("%s"), ""):find("default") end)
""" % (tmp_path / "settings.json"))
    assert code == 0, out
    assert json.loads((tmp_path / "settings.json").read_text()) == {"format": "tool", "think": 0, "attempts": 2, "model": "default", "executor": "local"}
    srv.close()


async def test_the_log_survives_being_deleted_with_bdelete(tmp_path):
    class Answer:
        async def chat(self, messages, tools, think=False, on_delta=None):
            return {"content": "fine"}

    root, d, srv, ws = await session(tmp_path, Answer())
    code, out = await nvim(tmp_path, d, srv, root, """
vim.cmd("edit contacts.py")
vim.cmd("CodelingLog")
vim.cmd("bdelete")
vim.cmd("6,13CodelingAsk what happens on error?")
wait("an answer", function() return find("codeling://answer") end)
""")
    assert code == 0 and "attempt to" not in out, out
    srv.close()
