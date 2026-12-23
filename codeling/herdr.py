"""Tells Herdr (https://herdr.dev, an app that manages agents) whether Codeling is working, blocked on the user, done or idle.
Herdr lists a terminal as an agent once the program in it writes an OSC 7501 status sequence: fields separated by ":", free text in base64.
A malformed one is dropped whole. Checked against herdr-core 0.1.23."""
import base64
import os


def inside():
    return bool(os.environ.get("HC_TERMINAL_ID"))  # set by herdr-core in the terminals it runs


def sequence(state, message=""):
    """state: idle, working, blocked, done, or clear (not an agent any more)."""
    msg = f":kind=permission:msg={base64.b64encode(message.encode()).decode()}" if message else ""
    return f"\x1b]7501;state={state}:app=codeling{msg}\x1b\\"
