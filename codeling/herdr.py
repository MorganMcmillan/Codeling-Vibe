"""Tells Herdr (https://herdr.dev, a terminal multiplexer for agents) whether Codeling is working, blocked on the user, or idle.
Herdr sets HERDR_* in its panes; anywhere else from_env() is None and nothing here runs. See https://herdr.dev/docs/add-herdr-support/"""
import asyncio
import os
import time

TIMEOUT = 2  # seconds a report may take; Herdr must never slow the TUI down


def from_env():
    env = os.environ
    if env.get("HERDR_ENV") == "1" and env.get("HERDR_BIN_PATH") and env.get("HERDR_PANE_ID"):
        return Herdr(env["HERDR_BIN_PATH"], env["HERDR_PANE_ID"])


class Herdr:
    def __init__(self, binary, pane):
        self.binary, self.pane = binary, pane

    async def _run(self, command, *args):
        """One herdr command. Failures are ignored: the integration is a courtesy, the TUI works without it."""
        try:
            p = await asyncio.create_subprocess_exec(
                self.binary, "pane", command, self.pane, "--source", "codeling", "--agent", "codeling", *args,
                "--seq", str(int(time.time() * 1000)),  # Herdr drops a number that is not higher than the last, also across restarts
                stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
        except OSError:
            return
        try:
            await asyncio.wait_for(p.wait(), TIMEOUT)
        except TimeoutError:
            pass
        finally:  # timed out, or cancelled because the TUI is closing
            if p.returncode is None:
                try:
                    p.kill()
                except ProcessLookupError:
                    pass

    async def report(self, state, message=""):
        await self._run("report-agent", "--state", state, *(["--message", message] if message else []))

    async def release(self):
        await self._run("release-agent")

    async def watch(self, get_state):
        """Reports get_state() -> (state, message) whenever it changes. One report at a time, so a slow Herdr only ever gets the latest state."""
        last = None
        while True:
            if (now := get_state()) != last:
                last = now
                await self.report(*now)
            await asyncio.sleep(0.25)
