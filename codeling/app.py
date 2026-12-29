"""Textual TUI frontend (stands in for the phone app). Talks only to the daemon over a websocket.
The editor is Vim-flavoured: highlighted lines act as a visual-line selection (see codeling/vim.py).
Keys (normal mode): arrows/hjkl/w/e move, shift+arrows or v highlight, d delete, c change, y yank, p/P paste, i/I/a/A insert,
Enter jumps to the prompt (Esc comes back),
A proposed edit is shown as a diff in the editor: Tab or Enter accepts, Esc rejects, Space tweaks, s stops a run.
Tweak edits a scratch copy of the file with the suggestion applied: Tab reviews the result, q discards it. F2 strict/highlight, F5 edit mode, Ctrl+S save, Ctrl+O open a file, F6 stop the model, F9 new session, F10 copy the model's output, F8 force output (cut thinking short), F3 audit, F7 or Ctrl+, settings."""
import asyncio
import difflib
import json
import re
import sys
import time
import uuid
from pathlib import Path

from rich.markdown import Markdown
from rich.style import Style
from rich.syntax import Syntax
from rich.text import Text
from textual.app import App, ComposeResult, SystemCommand
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.binding import Binding
from textual.message import Message
from textual.screen import ModalScreen
from textual.suggester import SuggestFromList
from textual.widgets import Button, Collapsible, Footer, Header, Input, OptionList, Select, Static
from websockets.asyncio.client import connect

from codeling import clip
from codeling import herdr
from codeling import steps
from codeling.cloud import CLOUD_MODELS, check_key, load_key, save_key
from codeling.launch import Launcher, models
from codeling.locks import apply_lines
from codeling.version import code_stamp
from codeling.vim import Editor

SPIN = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"
GUTTER = 5  # "> 12 " in front of every line
EXECUTORS = [("Run with: local model", "local")] + [("Run with: " + m["label"].split(" (")[0], m["id"]) for m in CLOUD_MODELS]  # who carries out an approved plan
EXECUTOR_NAMES = {v: k.removeprefix("Run with: ") for k, v in EXECUTORS}
REVIEW_KEYS = {"up", "down", "left", "right", "shift+up", "shift+down", "pageup", "pagedown"}  # with a suggestion on screen you can look around ...
REVIEW_CHARS = set("hjklJKwebgG{}vVyz/?nN")  # ... but nothing that changes the text


class HistoryInput(Input):
    """Prompt box where Up/Down walk through earlier prompts (so a failed send is one Up + Enter from a retry); Esc returns to the editor."""
    BINDINGS = [("up", "hist(-1)", "older prompt"), ("down", "hist(1)", "newer prompt"), ("escape", "back", "editor")]

    def __init__(self, *a, **k):
        super().__init__(*a, **k)
        self.history, self.pos, self.draft = [], 0, ""

    def remember(self, text):
        if text and (not self.history or self.history[-1] != text):
            self.history.append(text)
        self.pos = len(self.history)

    def action_hist(self, d):
        if not self.history:
            return
        if self.pos == len(self.history):
            self.draft = self.value  # keep what was being typed
        self.pos = max(0, min(len(self.history), self.pos + d))
        self.value = self.draft if self.pos == len(self.history) else self.history[self.pos]
        self.cursor_position = len(self.value)

    def action_back(self):
        next(a for a in self.ancestors if isinstance(a, EditorPane)).query_one(Code).focus()


CANCEL = "[@click=screen.cancel]Cancel (Esc)[/]"  # tappable: a phone keyboard may have no Esc
SCROLLOFF = 3  # rows kept between the cursor and the top / bottom edge while scrolling


REF = re.compile(r"(?<![\w./-])([\w./-]+\.\w+):(\d+)(?!\d)")  # path:line, as the grep modes print it


def linkify(text):
    """The model's text with every path:line underlined; Ctrl+click opens it (see Answer.on_click). Text, never markup: the model's words stay plain."""
    out = Text(text)
    for m in REF.finditer(text):
        out.stylize(Style(underline=True, meta={"ref": (m.group(1), int(m.group(2)))}), m.start(), m.end())
    return out


class Answer(Static):
    """A model answer in the log; clicking its blue "model:" label copies the answer, Ctrl+click on a path:line opens that file there."""

    def __init__(self, label, text):
        super().__init__(label)
        self.tooltip = "Click \"model:\" to copy this answer. Ctrl+click a file:line to open it."
        self.text = text

    def on_click(self, e):
        if e.ctrl and (ref := e.style.meta.get("ref")):
            e.stop()
            self.app.goto_ref(*ref)

    def action_copy(self):
        self.notify("Copied the answer." if clip.copy(self.text) else "No system clipboard tool found.")


class Suggestion:
    """A proposed edit that waits in the editor. The buffer is not touched until it is accepted."""

    def __init__(self, p, before, path, label=None):
        self.p, self.path, self.label = p, path, label  # label: "Step 2/5" in an agentic run, else None
        self.after = apply_lines(before, p["start"], p["end"], p["new_text"])
        self.tweaked = False

    def error(self):  # a proposal that does not compile can be tweaked but never accepted
        if not self.path.endswith(".py"):
            return ""
        try:
            compile(self.after, self.path, "exec")
            return ""
        except SyntaxError as e:
            return f"line {e.lineno}: {e.msg}"


def changed_range(old, new):
    """The rows (lo, hi) of `new` that differ from `old` (lists of lines), or None."""
    ops = [(j1, j2) for tag, _, _, j1, j2 in difflib.SequenceMatcher(None, old, new, autojunk=False).get_opcodes() if tag != "equal"]
    if not ops:
        return None
    lo = min(ops[0][0], len(new) - 1)
    return max(0, lo), max(lo, ops[-1][1] - 1, 0)


class Code(Static, can_focus=True):
    """Draws the editor buffer and forwards keys and mouse to its pane."""
    dragging = False

    def __init__(self, pane, **k):
        super().__init__(**k)
        self.pane = pane

    def colors(self, path, lines, slot="_hl"):
        """One styled Text per line for a .py file (Rich's Python highlighter), cached until the text changes; None for anything else."""
        if not (path or "").endswith(".py"):
            return None
        key = "\n".join(lines)
        if getattr(self, slot, (None,))[0] != key:
            out = Syntax(key, "python", theme="ansi_dark").highlight(key).split("\n")
            out = (list(out) + [Text()] * len(lines))[: len(lines)]  # the lexer adds or drops trailing newlines; the lines themselves match
            setattr(self, slot, (key, out))
        return getattr(self, slot)[1]

    def diff(self):
        """The screen lines, top to bottom, as (sign, row): " " and "-" are buffer rows, "+" is a row of the suggestion (which exists only on screen)."""
        ed, sg = self.pane.ed, self.pane.suggestion
        if not sg:
            added = set()
            if self.pane.scratch:  # mark what differs from the real file
                for tag, _, _, j1, j2 in difflib.SequenceMatcher(None, self.pane.scratch[1].lines, ed.lines, autojunk=False).get_opcodes():
                    if tag != "equal":
                        added.update(range(j1, j2))
            return [("*" if r in added else " ", r) for r in range(ed.lo, ed.hi + 1)]
        out = []
        for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(None, ed.lines, sg.after.splitlines(), autojunk=False).get_opcodes():
            out += [(" " if tag == "equal" else "-", r) for r in range(i1, i2) if ed.lo <= r <= ed.hi]
            if tag != "equal":
                out += [("+", r) for r in range(j1, j2)]
        return out

    def draw(self, align=None):
        p, ed = self.pane, self.pane.ed
        lo, hi = ed.sel()
        colored = self.colors(p.path, ed.lines)
        new = p.suggestion.after.splitlines() if p.suggestion else []
        new_colored = self.colors(p.path, new, "_hl_new") if p.suggestion else None
        t = Text(no_wrap=True, overflow="crop")  # long lines must not fold, or rows stop matching screen lines
        self.rows, last = [], ed.lo  # rows: the buffer row behind each screen line, for the mouse
        for sign, r in self.diff():
            if sign == "+":
                tint, mark, text, color = "on #14421c", "    +", new[r], new_colored
            else:
                last = r
                tint = "on #4d1717" if sign == "-" else "on #3a3a00" if lo <= r <= hi else ("on #003a3a" if p.lock and p.lock[0] <= r <= p.lock[1] else "")
                mark, text, color = f"{'>' if r == ed.row else ' '}{r + 1:3}{sign}", ed.lines[r], colored
            self.rows.append(last)
            t.append(mark, style="bold white on #14421c" if sign == "*" else tint)
            seg = color[r].copy() if color else Text(text)
            if tint:
                seg.stylize(tint)
            if sign != "+" and r == ed.row:  # the character under the cursor is reversed
                seg.pad_right(max(0, ed.col + 1 - len(seg)))
                seg.stylize("reverse", ed.col, ed.col + 1)
            t.append_text(seg)
            t.append("\n")
        self.update(t)
        self.call_after_refresh(p.scroll_view, align)

    def cursor_line(self):
        """The screen line the cursor is on; with a suggestion the screen has more lines than the buffer."""
        return next((y for y, (sign, r) in enumerate(self.diff()) if sign != "+" and r == self.pane.ed.row), 0)

    def on_key(self, e):
        if self.pane.key(e.key, e.character if e.is_printable else None):
            e.stop()
            e.prevent_default()

    def _at(self, e):
        rows = self.rows or [self.pane.ed.lo]
        return rows[max(0, min(len(rows) - 1, e.y))], max(0, e.x - GUTTER)

    def on_mouse_down(self, e):
        self.focus()
        self.capture_mouse()
        self.dragging = True
        self.pane.ed.set_cursor(*self._at(e))
        self.pane.redraw()

    def on_mouse_move(self, e):
        if self.dragging:
            self.pane.ed.set_cursor(*self._at(e), extend=True)  # the anchor stays where the drag began
            self.pane.redraw()

    def on_mouse_up(self, e):
        self.dragging = False
        self.release_mouse()


class Splitter(Static):
    """A drag handle: dragging resizes `target` (a widget id) along `axis`. `sign` -1: the target is after the handle, so dragging up/left grows it."""

    def __init__(self, target, axis, sign, **k):
        super().__init__("", **k)
        self.target, self.axis, self.sign, self.grab = target, axis, sign, None
        self.add_class(axis)

    def on_mouse_down(self, e):
        self.grab = (e.screen_x if self.axis == "x" else e.screen_y, self.target_widget().size)
        self.capture_mouse()

    def target_widget(self):
        return next(iter(self.parent.query(self.target)))

    def on_mouse_move(self, e):
        if not self.grab:
            return
        start, size = self.grab[0], self.grab[1]
        here = e.screen_x if self.axis == "x" else e.screen_y
        base = size.width if self.axis == "x" else size.height
        n = max(3, base + self.sign * (here - start))
        setattr(self.target_widget().styles, "width" if self.axis == "x" else "height", n)

    def on_mouse_up(self, e):
        self.grab = None
        self.release_mouse()


class EditorPane(Vertical):
    """An editor, its log and its prompt. The main screen has one; the plan editor is another."""

    def __init__(self, register, text="", path=None, window=None, mode="strict", edit="replace", main=False, **k):
        super().__init__(**k)
        self.ref = uuid.uuid4().hex[:8]  # replies from the daemon carry this, so they find the right view
        self.register, self.path, self.mode, self.edit, self.main = register, path, mode, edit, main
        self.ed = Editor(text.splitlines(), window, register)
        self.lock = None  # (lo, hi) rows highlighted for the model, shown in teal
        self.live = self.busy_since = self.pending = None
        self.suggestion = None  # a proposed edit shown as a diff in the editor, waiting to be accepted or rejected
        self.scratch = None  # while tweaking: (the suggestion, the real file's Editor, its lock); self.ed is then a scratch copy
        self.sent = None  # (path, first locked row, the locked lines) of the last prompt: a proposal must still match them
        self.batch = None  # batch mode (main pane only): None = off, else the queued selections [{file, edit, lines (lo, hi) 0-based, first, extra}]
        self.batch_ready = False  # the queue is approved and waits for the one prompt typed in the prompt box
        self.batch_plan = None  # the approved plan text when the selections are for a plan ("Select manually")
        self.job = self.job_cfg = None  # an agentic run (main pane only): the steps and where we are; job_cfg: (executor, key) chosen with the plan
        self.last_output = ""  # the model's latest answer, or its streamed text after an edit; F10 copies it
        self.disk_hash = ""
        self.z = False  # a "z" was just pressed, waiting for z / t / b

    def compose(self) -> ComposeResult:
        with VerticalScroll(id="codewrap"):
            yield Code(self, id="code")
        with Vertical(id="suggest"):
            yield Static(id="head")
            yield Static(id="warn")
            with Horizontal(id="buttons"):
                yield Button("Accept (Tab)", id="approve", variant="success", compact=True)
                yield Button("Tweak (Space)", id="tweak_btn", variant="warning", compact=True)
                yield Button("Reject (Esc)", id="deny", variant="error", compact=True)
                yield Button("Stop run (S)", id="stoprun", compact=True)
        yield Static("", id="vstatus")
        yield Splitter("#log", "y", -1, id="logsplit")
        yield VerticalScroll(id="log")
        with Horizontal(id="promptrow"):
            yield HistoryInput(placeholder="Tell the model what to change in the highlighted lines, Enter to send (Up/Down: history, Esc: back to editor)", id="prompt")
            yield Button("Force output", id="force", variant="warning")
            yield Button("Stop", id="stop", variant="error")
            yield Select([("Edit: replace", "replace"), ("Edit: insert", "insert"), ("Edit: delete", "delete"), ("Ask (no edit)", "ask"), ("Grep: File", "grep_file"), ("Grep: Codebase", "grep_codebase"), ("Plan: File", "plan_file"), ("Plan: Codebase", "plan_codebase")],
                         value=self.edit, allow_blank=False, id="editmode")
            yield Select(EXECUTORS, value=self.app.settings["executor"], allow_blank=False, id="executor")

    def on_mount(self):
        self.app.panes[self.ref] = self
        for b in self.query(Button):
            b.can_focus = False  # keep keys on the editor and the prompt
        self.query_one("#stop").display = self.query_one("#force").display = False
        self.query_one("#suggest").display = False
        self.query_one("#executor").display = self.edit.startswith("plan")
        self.redraw()
        if not self.main:
            self.query_one(Code).focus()

    def on_unmount(self):
        self.app.panes.pop(self.ref, None)
        if self.busy_since is not None:
            asyncio.create_task(self.app.send(type="cancel", ref=self.ref))

    # --- editor ---
    def scroll_view(self, align=None, tries=20):
        """Keep the cursor on screen, SCROLLOFF rows from either edge (like Vim); align is t / z / b to put it at the top / middle / bottom."""
        wrap = self.query_one("#codewrap")
        code = self.query_one(Code)
        h, y, top = wrap.size.height, code.cursor_line(), round(wrap.scroll_y)
        if h <= 0:
            return
        so = min(SCROLLOFF, (h - 1) // 2)
        changed = [n for n, (sign, _) in enumerate(code.diff()) if sign != " "] if align == "diff" else []
        if changed:  # a new suggestion: show all of it with some context, or its start when it is taller than the view
            top = min(max(top, changed[-1] + so + 1 - h), changed[0] - so)
        elif align in ("t", "z", "b"):
            top = {"t": y, "z": y - h // 2, "b": y - h + 1}[align]
        elif y < top + so:
            top = y - so
        elif y > top + h - 1 - so:
            top = y - (h - 1 - so)
        w, x, left = wrap.scrollable_content_region.width, GUTTER + self.ed.col, round(wrap.scroll_x)
        if x < w:
            left = 0  # keeps the line numbers in view whenever the cursor fits beside them
        elif not left <= x < left + w:
            left = x - w // 2
        wrap.scroll_to(x=left, y=max(0, top), animate=False)  # sideways only matters on a narrow screen, where #code is as wide as its longest line
        if tries and wrap.virtual_size.height < len(code.diff()):  # the layout has not grown to the new text yet, so the scroll was clamped: redo it
            self.set_timer(0.02, lambda: self.scroll_view(align, tries - 1))

    def redraw(self, align=None):
        self.query_one(Code).draw(align)
        ed = self.ed
        mode = "INSERT" if ed.mode == "insert" else "NORMAL"
        self.query_one("#vstatus", Static).update(Text(
            ("SCRATCH  " if self.scratch else "") + f"-- {mode} --  {ed.row + 1}:{ed.col + 1}  lines {ed.lo + 1}-{ed.hi + 1}  {'[modified]' if ed.modified else ''}  "
            f"model: {self.mode.upper()} / {self.edit.upper()}" + (f"  BATCH: {len(self.batch)} queued" + ("; type the prompt and press Enter" if self.batch_ready else "") if self.batch is not None else ""), style="dim"))
        if self.main:
            self.app.sub_title = f"{self.path or '-'}"

    def key(self, key, ch):
        ed = self.ed
        if self.suggestion:
            if key in ("tab", "enter"):
                self.accept()
                return True
            if key == "escape":
                self.decide("deny")
                return True
            if key == "space":
                self.tweak()
                return True
            if ch in ("s", "S") and self.suggestion.label:
                self.decide("stop")
                return True
            if key not in REVIEW_KEYS and ch not in REVIEW_CHARS:
                return ch is not None  # swallow typing; let ctrl and function keys reach their bindings
        if self.scratch and ed.mode == "normal":
            if key == "tab":
                self.finish_scratch(True)
                return True
            if ch == "q":
                self.finish_scratch(False)
                return True
        if ed.mode == "normal" and key == "enter" and self.batch is not None:  # batch mode: the highlighted lines become a queued edit
            lo, hi = ed.sel()
            self.app.push_screen(BatchScreen(self.path, lo, hi, ed.lines[lo]), lambda res, f=self.path, lo=lo, hi=hi: self.queue(res, f, lo, hi))
            return True
        if ed.mode == "normal" and key == "enter":
            self.query_one("#prompt").focus()
            return True
        z, self.z = self.z, False
        if ed.mode == "normal" and z and ch in ("z", "t", "b"):  # zz / zt / zb
            self.redraw(ch)
            return True
        if ed.mode == "normal" and ch == "z":
            self.z = True
            return True
        if ed.mode == "normal" and ch in ("p", "P") and (sys_text := clip.paste()):
            ed.register[:] = sys_text.removesuffix("\n").split("\n")  # paste what is on the system clipboard (always as whole lines)
        if ed.mode == "normal" and ch in ("/", "?"):
            self.app.push_screen(SearchScreen(ch), lambda text: text is not None and self.find(text or self.app.last_search[0], 1 if ch == "/" else -1))
            return True
        if ed.mode == "normal" and ch in ("n", "N"):
            self.find(self.app.last_search[0], self.app.last_search[1] * (1 if ch == "n" else -1), remember=False)
            return True
        handled = ed.key(key, ch)
        if ed.yanked is not None:
            ok = clip.copy(ed.yanked + "\n")  # linewise, like Vim: a trailing newline keeps blank lines intact
            ed.yanked = None
            self.log_line(Text(f"yanked {len(ed.register)} line(s)" + ("" if ok else " (no system clipboard tool found; kept in the editor only)"), style="dim"))
        if handled:
            self.redraw()
        return handled

    def find(self, pattern, d, remember=True):
        """Search for pattern in direction d (1 down, -1 up). / and ? remember both for n / N; n and N do not change them, so N always means "against the last / or ?"."""
        if not pattern:
            return self.log_line(Text("No previous search. Press / or ? first.", style="yellow"))
        if remember:
            self.app.last_search = (pattern, d)
        if not self.ed.search(pattern, d):
            self.log_line(Text(f"pattern not found: {pattern}", style="yellow"))
        self.redraw()

    def load(self, path, text, disk_hash):
        self.path, self.disk_hash, self.lock = path, disk_hash, None
        self.apply_text(text)
        self.query_one(Code).focus()

    # --- a suggestion: a proposed edit, shown in place ---
    def suggest(self, p):
        label = f"Step {self.job['i'] + 1}/{len(self.job['steps'])}" if self.job else None
        self.suggestion = Suggestion(p, self.ed.text(), self.path, label)
        self.ed.mode = "normal"  # so Tab, Space and Esc act on the suggestion
        if not p["start"] - 1 <= self.ed.row <= p["end"] - 1:  # you moved away while the model worked
            self.ed.set_cursor(max(self.ed.lo, min(self.ed.hi, p["start"] - 1)))
        self.show_suggestion()
        self.query_one(Code).focus()

    def show_suggestion(self):
        """The bar under the editor (what the edit is, warnings, buttons) and the diff itself."""
        sg = self.suggestion
        self.query_one("#suggest").display = bool(sg or self.scratch)
        accept, deny = self.query_one("#approve", Button), self.query_one("#deny", Button)
        self.query_one("#tweak_btn").display = bool(sg)
        self.query_one("#stoprun").display = bool(sg and sg.label)
        warn = self.query_one("#warn", Static)
        if sg:
            p, err = sg.p, sg.error()
            self.query_one("#head", Static).update(Text.assemble(
                (f"{sg.label}  ", "bold magenta") if sg.label else "", ("OUTSIDE HINT ", "bold red") if p.get("flagged") else "", (p["summary"], "bold"),
                (" (tweaked)", "italic") if sg.tweaked else "", (" (no change)", "italic") if sg.after == self.ed.text() else ""))
            shrinks = p.get("shrinks") and not sg.tweaked
            if err:
                warn.update(Text.assemble(("MALFORMED: ", "bold red"), f"{err}. Accept is disabled until it compiles. Press Tweak to fix it by hand, "
                                          "or highlight just the broken lines there and ask the model about them."))
            elif shrinks:
                warn.update(Text.assemble(("WARNING: ", "bold red"), "this replaces most of the locked lines with far fewer. If you only wanted to ADD code, reject it, "
                                          "switch the edit mode to INSERT (F5 or the button), and retry with Up + Enter. Or press Tweak to fix the text by hand."))
            warn.display = bool(err or shrinks)
            accept.label, accept.disabled = "Accept (Tab)", bool(err)
            deny.label = "Skip step (Esc)" if sg.label else "Reject (Esc)"
        elif self.scratch:
            self.query_one("#head", Static).update(Text(f"Scratch copy of {self.path} with the suggestion applied. The file is unchanged until you accept the review.", style="bold"))
            warn.display = False
            accept.label, accept.disabled, deny.label = "Review (Tab)", False, "Discard tweak (q)"
        self.redraw("diff" if sg else None)

    def reviewing(self):
        """True, with a reminder, while a suggestion or a tweak waits: whatever would move the file under it has to wait."""
        if self.suggestion:
            self.log_line(Text("Accept (Tab) or reject (Esc) the suggestion first.", style="yellow"))
        elif self.scratch:
            self.log_line(Text("Finish the tweak first: Tab to review it, or q to discard it.", style="yellow"))
        return bool(self.suggestion or self.scratch)

    def stale(self):
        """Why a proposal that just arrived no longer belongs on screen, or None."""
        path, lo, lines = self.sent
        if self.path != path:
            return f"it was made for {path}, and {self.path} is open now"
        if self.ed.lines[lo : lo + len(lines)] != lines:
            return "the highlighted lines changed while the model was working"

    def accept(self):
        if not self.suggestion:
            self.finish_scratch(True)
        elif self.suggestion.error():
            self.notify("Malformed: it does not compile yet. Press Space to tweak it first.", severity="warning")
        else:
            self.decide("approve")

    def tweak(self):
        """Edit a scratch copy of the file with the suggestion applied. A suggestion made inside the scratch copy is just applied to it."""
        sg, self.suggestion = self.suggestion, None
        rows = changed_range(self.ed.lines, sg.after.splitlines())
        if self.scratch:
            self.apply_text(sg.after, lock=rows)
        else:
            self.scratch = (sg, self.ed, self.lock)
            self.ed, self.lock = Editor(sg.after.splitlines(), None, self.register), None
            if rows:
                self.ed.set_cursor(rows[0])
        self.show_suggestion()
        self.query_one(Code).focus()

    def finish_scratch(self, keep):
        """Back to the real file, with the suggestion now holding the scratch copy's text (keep) or what it held before."""
        if self.busy_since is not None:
            return self.log_line(Text("Wait for the model, or press Stop (F6) first.", style="yellow"))
        sg, scratch = self.scratch[0], self.ed
        (self.ed, self.lock), self.scratch = self.scratch[1:], None
        if keep and scratch.text() != sg.after:
            sg.after, sg.tweaked = scratch.text(), True
        self.suggestion = sg
        self.show_suggestion()
        self.query_one(Code).focus()

    def decide(self, action):
        sg, self.suggestion = self.suggestion, None
        self.show_suggestion()
        self.decided((action, sg.after), sg.p)

    def apply_text(self, text, window=None, lock=None):
        self.ed = Editor(text.splitlines(), window, self.register)
        self.lock = lock
        self.suggestion = None
        self.query_one("#suggest").display = bool(self.scratch)
        if lock and not window:
            self.ed.set_cursor(lock[0])
        if self.main:
            self.ed.mark_saved()
        self.redraw()

    def toggle_mode(self):
        self.mode = "highlight" if self.mode == "strict" else "strict"
        self.redraw()

    def cycle_edit(self):  # like Vim modes: restrict which kind of edit the model may make; ask means no edit at all
        self.query_one("#editmode", Select).value = {"replace": "insert", "insert": "delete", "delete": "ask", "ask": "grep_file", "grep_file": "grep_codebase", "grep_codebase": "plan_file", "plan_file": "plan_codebase", "plan_codebase": "replace"}[self.edit]

    def on_select_changed(self, e):
        if e.select.id == "editmode":
            self.edit = e.value
            self.query_one("#executor").display = self.edit.startswith("plan") or self.batch is not None
            self.redraw()
            e.stop()
            if self.edit.startswith("plan"):
                asyncio.create_task(self.app.ensure_executor())
        elif e.select.id == "executor":
            self.app.settings["executor"] = e.value
            self.app.save_settings()
            e.stop()
            asyncio.create_task(self.app.ensure_executor())

    def on_button_pressed(self, e):
        if e.button.id == "stop":
            self.stop()
            e.stop()
        elif e.button.id == "force":
            self.force()
            e.stop()
        elif self.scratch and not self.suggestion and e.button.id in ("approve", "deny"):
            self.finish_scratch(e.button.id == "approve")
            e.stop()
        elif self.suggestion and e.button.id in ("approve", "tweak_btn", "deny", "stoprun"):
            {"approve": self.accept, "tweak_btn": self.tweak, "deny": lambda: self.decide("deny"), "stoprun": lambda: self.decide("stop")}[e.button.id]()
            e.stop()

    # --- log ---
    def log_line(self, s, widget=None):  # s: a Text (any content) or a str of trusted markup written in this file; never put model/tool/git text in a str
        log = self.query_one("#log")
        follow = log.scroll_y >= log.max_scroll_y - 1  # only follow the output if the user has not scrolled up
        log.mount(widget or Static(s))
        if follow:
            log.scroll_end(animate=False)

    async def start_live(self):
        """A dropdown at the end of the log: its title is the spinner, its body is the model's output as it streams in."""
        self.live_text = Text()
        self.live_view = Static(self.live_text)
        self.live = Collapsible(self.live_view, title="model is working...", collapsed=True)
        self.busy_since = time.monotonic()
        self.query_one("#stop").display = self.query_one("#force").display = True
        log = self.query_one("#log")
        await log.mount(self.live)
        log.scroll_end(animate=False)

    def live_append(self, sub, text):
        if self.live is None:
            return
        style = {"thinking": "dim italic", "tool": "cyan", "step": "bold dim"}.get(sub, "")
        self.live_text.append(text, style=style)
        log = self.query_one("#log")
        follow = log.scroll_y >= log.max_scroll_y - 1
        self.live_view.update(self.live_text)
        if follow and not self.live.collapsed:
            log.scroll_end(animate=False)

    def end_live(self, stopped=False):
        if self.live is not None:
            self.last_output = self.live_text.plain
            secs = time.monotonic() - self.busy_since
            self.live.title = f"{'stopped' if stopped else 'model output'} ({len(self.live_text)} chars, {secs:.0f}s)"
        self.live, self.busy_since = None, None
        self.query_one("#stop").display = self.query_one("#force").display = False

    def tick(self):
        if self.live is not None and self.busy_since is not None:
            t = time.monotonic() - self.busy_since
            self.live.title = f"{SPIN[int(t * 10) % 10]} model is working... {t:.0f}s  (click to watch)"

    def force(self):  # cut the model's thinking short: it is handed its notes and must call a tool now
        if self.busy_since is not None:
            asyncio.create_task(self.app.send(type="force", ref=self.ref))

    def stop(self):
        if self.busy_since is not None:
            asyncio.create_task(self.app.send(type="cancel", ref=self.ref))

    # --- talking to the daemon ---
    async def on_input_submitted(self, e):
        e.stop()
        value = e.value.strip()
        if value.startswith("!") and value[1:].strip():  # a shell command, run in the project; the model sees its output on the next prompt
            e.input.remember(value)
            e.input.value = ""
            self.log_line(Text.assemble(("$ ", "bold"), value[1:].strip()))
            return await self.app.send(type="shell", ref=self.ref, cmd=value[1:].strip())
        if value and self.suggestion:
            return self.reviewing()
        if self.scratch and self.edit.startswith("plan"):
            return self.reviewing()
        if self.batch_ready and value:  # the one prompt for every queued selection
            if self.run_batch(value):
                e.input.remember(value)
                e.input.value = ""
            return
        if not self.path or not value:
            return
        if self.edit.startswith("plan") and self.ed.modified:
            return self.log_line(Text("Save first (Ctrl+S): the plan's steps open and save files.", style="yellow"))
        lo, hi = self.ed.sel()
        e.input.remember(value)
        e.input.value = ""
        self.log_line(Text.assemble(("you", "bold"), f" ({self.mode} {lo + 1}-{hi + 1}): {value}"))
        await self.send_prompt(value, lo, hi, self.edit)

    async def send_prompt(self, value, lo, hi, edit, mode=None, **extra):
        self.sent = (self.path, lo, self.ed.lines[lo : hi + 1])
        self.lock = (lo, hi)
        self.redraw()
        await self.start_live()
        await self.app.send(type="prompt", ref=self.ref, path=self.path, start=lo + 1, end=hi + 1, mode=mode or self.mode, edit=edit, prompt=value,
                            text=self.ed.text(), think=self.app.settings["think"], attempts=self.app.settings["attempts"], format=self.app.settings["format"], **extra)

    def run_plan(self, res, lock, executor, file):
        """The plan popup closed. Approved: the planner turns the plan (tweaks included) into steps, then the executor does them one at a time (see receive "steps")."""
        if not res or res[0] not in ("approve", "manual"):
            return self.log_line(Text("denied", style="yellow"))
        if res[0] == "manual":  # the user picks the places: batch mode, with the plan as the context of every step
            if self.ed.modified:
                return self.log_line(Text("Save first (Ctrl+S): a batch's edits open and save files.", style="yellow"))
            asyncio.create_task(self.app.send(type="plan.save", path=file, text=res[1]))
            return self.start_batch(plan=res[1])
        cloud = executor != "local"
        asyncio.create_task(self.app.ensure_executor())
        if cloud and not (key := load_key()):
            return self.log_line(Text("The executor is a Claude model: set an Anthropic API key in settings (F7) first.", style="red"))
        asyncio.create_task(self.app.send(type="plan.save", path=file, text=res[1]))  # the file keeps the plan as it was approved
        self.job_cfg = (executor, key if cloud else None)
        self.log_line(Text(f"finding where each part of the plan goes; then {EXECUTOR_NAMES[executor]} does the steps one at a time", style="dim"))
        asyncio.create_task(self.send_prompt(res[1], *lock, "locate"))

    # --- batch mode: the user's own highlights replace the planner ---
    def start_batch(self, plan=None):
        if not self.main or self.job:
            return self.log_line(Text("Batch mode is for the main editor, and not during a run.", style="yellow"))
        if self.ed.modified:
            return self.log_line(Text("Save first (Ctrl+S): a batch's edits open and save files.", style="yellow"))
        self.batch, self.batch_ready, self.batch_plan = [], False, plan
        self.query_one("#executor").display = True
        self.log_line(Text("batch mode: highlight lines (shift+down, or V), press Enter to queue them as replace / insert after / delete; F4 when done, then type the one prompt for all of them.", style="cyan"))
        self.redraw()

    def end_batch(self, why):
        self.batch, self.batch_ready, self.batch_plan = None, False, None
        self.query_one("#executor").display = self.edit.startswith("plan")
        self.log_line(Text(why, style="dim"))
        self.query_one("#prompt").focus()
        self.redraw()

    def toggle_batch(self):
        if self.reviewing():
            return
        if self.batch is None:
            self.start_batch()
        elif not self.batch:
            self.end_batch("batch mode off")
        else:
            self.app.push_screen(BatchRunScreen(len(self.batch)), self.batch_done)

    def queue(self, res, file, lo, hi):
        if not res or self.batch is None:
            return
        edit, extra = res
        clash = next((q for q in self.batch if q["file"] == file and q["lines"][0] <= hi and lo <= q["lines"][1]), None)
        if clash:
            return self.log_line(Text(f"not queued: lines {lo + 1}-{hi + 1} overlap a queued edit (lines {clash['lines'][0] + 1}-{clash['lines'][1] + 1})", style="yellow"))
        self.batch.append(dict(file=file, edit=edit, lines=(lo, hi), first=self.ed.lines[lo], extra=extra))
        self.log_line(Text(f"queued {len(self.batch)}: {edit} {file} lines {lo + 1}-{hi + 1}" + (f": {extra}" if extra else ""), style="cyan"))
        self.redraw()

    def batch_done(self, what):
        if what == "discard":
            self.end_batch("batch discarded")
        elif what == "run":  # approved: now the one prompt
            self.batch_ready = True
            box = self.query_one("#prompt", Input)
            if self.batch_plan:
                box.value = "Carry out the approved plan for this selection."
            box.focus()
            self.redraw()

    def run_batch(self, prompt):
        """The one prompt goes to every queued selection, plus its extra instructions. Each file's edits run from the bottom up, so an edit never moves the lines of one still waiting. Then the plan-mode run takes over. True when it started."""
        if self.ed.modified:
            return self.log_line(Text("Save first (Ctrl+S): a batch's edits open and save files.", style="yellow")) and False
        executor = self.app.settings["executor"]
        cloud = executor != "local"
        if cloud and not (key := load_key()):
            return self.log_line(Text("The executor is a Claude model: set an Anthropic API key in settings (F7) first.", style="red")) and False
        asyncio.create_task(self.app.ensure_executor())
        files = list(dict.fromkeys(q["file"] for q in self.batch))
        order = sorted(self.batch, key=lambda q: (files.index(q["file"]), -q["lines"][0]))
        task = lambda q: "Delete these lines." if q["edit"] == "delete" else prompt + (f"\nExtra instructions for this selection: {q['extra']}" if q["extra"] else "")
        run = [dict(file=q["file"], edit=q["edit"], lines=(q["lines"][0] + 1, q["lines"][1] + 1), first=q["first"], task=task(q)) for q in order]
        plan = bool(self.batch_plan)
        self.batch, self.batch_ready, self.batch_plan = None, False, None
        self.query_one("#executor").display = self.edit.startswith("plan")
        self.log_line(Text.assemble(("you", "bold"), f" (batch): {prompt}"))
        self.log_line(Text(f"running {len(run)} queued edits, bottom of each file first, with {EXECUTOR_NAMES[executor]}", style="dim"))
        self.job = dict(steps=run, i=0, wait=None, opened=None, executor=executor, key=key if cloud else None, plan=plan)
        asyncio.create_task(self.next_step())
        return True

    # --- an agentic run: the steps of an approved plan, one proposal at a time ---
    def close_opened(self):  # the blank lines opened for an insert that was not applied go away again
        if self.job and self.job["opened"]:
            at, n = self.job["opened"]
            del self.ed.lines[at : at + n]
            self.ed.hi = len(self.ed.lines) - 1
            self.job["opened"] = None
            self.redraw()

    def end_run(self, why):
        if self.job:
            self.close_opened()
            left = self.job["steps"][self.job["i"] :]
            self.log_line(Text(f"run {why}" + (f"; not done: " + "; ".join(f"{s['edit']} {s['file']}: {s['task'][:60]}" for s in left) if left else ""), style="yellow"))
            self.job = None

    async def skip_step(self, why):
        self.close_opened()
        self.log_line(Text(f"skipped step {self.job['i'] + 1}: {why}", style="yellow"))
        self.job["i"] += 1
        await self.next_step()

    async def next_step(self):
        r = self.job
        if r["i"] >= len(r["steps"]):
            self.job = None
            return self.log_line(Text("run finished", style="green"))
        s, r["wait"] = r["steps"][r["i"]], None
        if s["edit"] == "create":  # the daemon makes the file and the app opens it; the step goes on when it has loaded
            r["wait"] = "file"
            await self.app.send(type="file.create", ref=self.ref, path=s["file"])
        elif s["file"] != self.path:
            r["wait"] = "file"
            await self.app.send(type="file.get", ref=self.ref, path=s["file"])
        else:
            await self.do_step()

    async def do_step(self):
        """Highlight where this step goes, set its edit mode, and ask the executor: what the user would do by hand."""
        r = self.job
        s, ed, kind = r["steps"][r["i"]], self.ed, r["steps"][r["i"]]["edit"]
        r["wait"] = None
        anchor = (s.get("symbol"), s.get("line"))
        found = steps.span(ed.text(), self.path, *anchor) if any(anchor) else None
        if s.get("lines"):  # a batch step: the user's own highlight, still the same lines if the first one reads as it did
            found = s["lines"] if ed.lines[s["lines"][0] - 1 : s["lines"][0]] == [s["first"]] else "the lines changed since they were queued"
        if isinstance(found, str):
            return await self.skip_step(found)
        if kind in ("replace", "delete"):
            lo, hi = found[0] - 1, found[1] - 1
        elif not ed.text().strip():  # an empty file: the lock is its one blank line
            lo = hi = 0
        else:  # a new definition: open blank lines after the anchor (or at the end) and lock the last of them
            at = found[1] if found else len(ed.lines)
            gap = ["", ""] if self.path.endswith(".py") else [""]
            ed.lines[at:at] = gap + [""]
            ed.hi, r["opened"] = len(ed.lines) - 1, (at, len(gap) + 1)
            lo = hi = at + len(gap)
        ed.set_cursor(lo)
        ed.set_cursor(hi, extend=True)
        mode = "insert" if kind == "create" else kind
        self.edit = self.query_one("#editmode", Select).value = mode
        self.redraw("z")
        executor, key = r["executor"], r["key"]
        self.log_line(Text.assemble(("step ", "bold"), f"{r['i'] + 1}/{len(r['steps'])} ({kind} {s['file']}): {s['task']}"))
        await self.send_prompt(s["task"], lo, hi, mode, mode="strict", executor=executor, tests=str(s.get("tests") or (f"test_{s['symbol'].split('.')[-1]}" if s.get("symbol") else "")),  # no tests named: the usual test_<function> ones
                                **({"key": key} if key else {}), **({"use_plan": True} if r.get("plan") else {}))

    async def save(self):
        await self.app.send(type="file.save", ref=self.ref, path=self.path, text=self.ed.text(), disk_hash=self.disk_hash, source="user", summary="edit")

    async def receive(self, m):
        t = m["type"]
        if t in ("proposal", "no_proposal", "error", "cancelled", "answer", "plan", "steps"):
            self.end_live(stopped=t == "cancelled")
        if t == "stream":
            self.live_append(m["sub"], m["text"])
        elif t == "event":
            self.log_line(Text(m["text"], style="dim"))
        elif t == "shell":
            self.log_line(Text(m["text"].rstrip() or "(no output)"))
            self.log_line(Text(f"exit {m['code']}; ask the model about it, it has seen the output", style="green" if m["code"] == 0 else "red"))
        elif t == "answer":
            self.last_output = m["text"]
            label = Text.assemble((" model: ", Style(color="cyan", bold=True, meta={"@click": "copy"})), linkify(m["text"]))
            self.log_line(label, Answer(label, m["text"]))
        elif t == "no_proposal":
            self.log_line(Text("no proposal produced", style="yellow"))
            if self.job and not self.scratch:  # a prompt inside a tweak is not the run's step
                await self.skip_step("the model produced no proposal")
        elif t == "cancelled":
            self.log_line(Text("stopped", style="yellow"))
            if not self.scratch:
                self.end_run("stopped")
        elif t == "error":
            self.pending = None
            self.log_line(Text(m["text"], style="red"))
            if not self.scratch:
                self.end_run("stopped by an error")
        elif t == "steps":
            executor, key = self.job_cfg
            for n, s in enumerate(m["steps"], 1):
                self.log_line(Text(f"{n}. {s['edit']} {s['file']} {s.get('symbol') or s.get('line') or ''}: {s['task']}", style="dim"))
            self.job = dict(steps=m["steps"], i=0, wait=None, opened=None, executor=executor, key=key, plan=True)
            await self.next_step()
        elif t == "audit":
            for r in m["rows"]:
                self.log_line(Text.assemble(("audit ", "cyan"), f"{r['ts']} {r['tool']} {r['outcome']} {r['bytes']}B"))
        elif t == "plan":
            self.last_output = m["text"]
            ex = self.app.settings["executor"]
            self.app.push_screen(PlanScreen(m, EXECUTOR_NAMES[ex]), lambda res, lock=self.lock, f=m["file"]: self.run_plan(res, lock, ex, f))
        elif t == "proposal":
            if why := self.stale():
                self.log_line(Text(f"suggestion discarded: {why}", style="yellow"))
                if self.job and not self.scratch:
                    await self.skip_step(why)
            else:
                self.suggest(m)
        elif t == "saved":
            self.disk_hash = m["hash"]
            if self.pending:
                (after, lock), self.pending = self.pending, None
                self.apply_text(after, lock=lock)
            else:
                self.ed.mark_saved()
                self.redraw()
            self.log_line(Text.assemble(("saved ", "green"), m["commit"]))
            if self.job and self.job["wait"] == "save":  # the step's edit is on disk: the next one
                self.job["i"] += 1
                await self.next_step()

    def decided(self, res, p):
        action, after = res[0], res[1]
        nl = p.get("new_lock")
        lock = (nl["start"] - 1, nl["end"] - 1) if nl else None
        if action == "approve" and after != apply_lines(self.ed.text(), p["start"], p["end"], p["new_text"]):
            lock = changed_range(self.ed.lines, after.splitlines())  # tweaked: the proposal's own line numbers no longer hold
        if self.scratch:  # a suggestion inside a tweak only changes the scratch copy
            if action == "approve":
                self.apply_text(after, lock=lock)
            else:
                self.log_line(Text("denied", style="yellow"))
            return self.show_suggestion()
        if self.job and action == "stop":
            return self.end_run("stopped by you")
        if action != "approve":
            self.log_line(Text("denied", style="yellow"))
            if self.job:
                asyncio.create_task(self.skip_step("denied"))
            return
        if self.job:
            self.job["wait"], self.job["opened"] = "save", None  # the blank lines are part of the saved text now
        if self.main:  # approving applies the change to the buffer, saves the file and commits it
            self.pending = (after, lock)
            asyncio.create_task(self.app.send(type="file.save", ref=self.ref, path=self.path, text=after, disk_hash=self.disk_hash, source="proposal", summary=p["summary"]))
        else:  # inside the plan's editor approving only changes that view's text
            self.apply_text(after, lock=lock)


class BatchScreen(ModalScreen):
    """Batch mode: what the highlighted lines mean. R replace and I insert after ask for optional extra instructions; D delete queues at once; Esc cancels. Dismisses with (edit, extra) or None."""
    BINDINGS = [("escape", "cancel", "cancel"), ("r", "kind('replace')", "replace"), ("i", "kind('insert')", "insert after"), ("d", "kind('delete')", "delete")]

    def __init__(self, path, lo, hi, first):
        super().__init__()
        self.where, self.kind = f"{path} lines {lo + 1}-{hi + 1}", None
        self.first = first

    def compose(self) -> ComposeResult:
        with Vertical(id="settings"):
            yield Static(Text(f"Queue {self.where}", style="bold"))
            yield Static(Text(self.first[:70], style="dim"))
            yield Static("[@click=screen.kind('replace')]R  replace these lines[/]")
            yield Static("[@click=screen.kind('insert')]I  insert new code after them[/]")
            yield Static("[@click=screen.kind('delete')]D  delete them[/]")
            yield Static("[@click=screen.cancel]Esc  cancel[/]")
            yield Input(id="task", placeholder="(optional) extra instructions for this selection")

    def on_mount(self):
        self.query_one(Input).display = self.query_one(Input).disabled = True  # not focusable, so the letter keys reach the bindings until R or I is pressed

    def action_kind(self, kind):
        if self.kind:
            return
        if kind == "delete":
            self.dismiss(("delete", ""))  # not returned: a tapped link awaits what the action returns, and would wait for itself
            return
        self.kind = kind
        box = self.query_one(Input)
        box.display, box.disabled = True, False
        self.call_after_refresh(box.focus)

    def on_input_submitted(self, e):
        e.stop()
        self.dismiss((self.kind, e.value.strip()))

    def action_cancel(self):
        self.dismiss(None)


class BatchRunScreen(ModalScreen):
    """F4 with a queue: approve it (the prompt box takes the one prompt), throw it away, or keep queueing. Dismisses with "run", "discard" or None."""
    BINDINGS = [("enter", "run", "run"), ("d", "discard", "discard"), ("escape", "keep", "keep queueing")]

    def __init__(self, n):
        super().__init__()
        self.n = n

    def compose(self) -> ComposeResult:
        with Vertical(id="settings"):
            yield Static(Text(f"{self.n} queued edit(s)", style="bold"))
            yield Static("[@click=screen.run]Enter  approve, then type the one prompt for all of them[/]")
            yield Static("[@click=screen.discard]D  discard the queue[/]")
            yield Static("[@click=screen.keep]Esc  keep queueing[/]")

    def action_run(self):
        self.dismiss("run")

    def action_discard(self):
        self.dismiss("discard")

    def action_keep(self):
        self.dismiss(None)


class PlanScreen(ModalScreen):
    """A plan from Plan mode, rendered as markdown. Approve hands it to the executor model; Tweak edits the plan text by hand; Select manually: you pick the places.
    Dismisses with (action, plan text)."""

    BINDINGS = [("escape", "deny", "deny"), ("enter", "approve", "approve"), ("space", "tweak", "tweak"), ("m", "manual", "select manually")]

    def __init__(self, m, executor):
        super().__init__()
        self.path, self.text, self.tweaked = m["file"], m["text"], False  # the real path: Tweak can prompt the model on it
        self.summary = f"Plan ({m['file']}). Approve: the planner finds where each part goes, then {executor} does the steps one at a time. M: pick the places yourself (batch mode)."

    def compose(self) -> ComposeResult:
        with Vertical(id="modal"):
            with VerticalScroll(id="body"):  # scrolls (wheel, arrows, PageUp/Down) so a long plan never pushes the buttons away
                yield Static(id="head")
                yield Static(id="plan")
            with Horizontal(id="buttons"):
                yield Button("Approve (Enter)", id="approve", variant="success")
                yield Button("Tweak (Space)", id="tweak_btn", variant="warning")
                yield Button("Deny (Esc)", id="deny", variant="error")
                yield Button("Select manually (M)", id="manual", variant="primary")

    def on_mount(self):
        for b in self.query(Button):
            b.can_focus = False  # a focused button would swallow Enter/Space; the keys are screen bindings
        self.query_one("#body").focus()
        self.refresh_view()

    def refresh_view(self):
        self.query_one("#head", Static).update(Text.assemble((self.summary, "bold"), (" (tweaked)", "italic") if self.tweaked else ""))
        self.query_one("#plan", Static).update(Markdown(self.text))

    def action_approve(self):
        self.dismiss(("approve", self.text))

    def action_deny(self):
        self.dismiss(("deny", None))

    def action_manual(self):  # pick the places by hand (batch mode) instead of letting the planner find them
        self.dismiss(("manual", self.text))

    def action_tweak(self):
        self.app.push_screen(EditorScreen(self.text, self.path), self.back_from_tweak)

    def back_from_tweak(self, res):
        if res is not None:
            self.text, self.tweaked = res, True
            self.refresh_view()

    def on_button_pressed(self, e):
        {"tweak_btn": self.action_tweak, "approve": self.action_approve, "deny": self.action_deny, "manual": self.action_manual}[e.button.id]()


class EditorScreen(ModalScreen):
    """The plan's editor. Highlight and prompt the model as in the main editor."""

    def __init__(self, text, path):
        super().__init__()
        self.args = (text, path)

    def compose(self) -> ComposeResult:
        text, path = self.args
        with Vertical(id="modal"):
            yield Static(Text("Tweak the plan: edit it by hand, or highlight lines and prompt the model.", style="bold"))
            yield EditorPane(self.app.register, text, path, None, "highlight", "replace")
            with Horizontal(id="tweakbtns"):
                yield Button("Use this", id="use", variant="success")
                yield Button("Cancel tweak", id="cancel", variant="error")

    def on_button_pressed(self, e):
        pane = self.query_one(EditorPane)
        if e.button.id == "use":
            self.dismiss(pane.ed.text())
        elif e.button.id == "cancel":
            self.dismiss(None)


THINK_STOPS = (0, 256, 512, 1024, 2048, 4096)  # token budget for the model's thinking; 0 = off
ATTEMPT_STOPS = (1, 2, 3, 4, 5)  # failed attempts in a row before a bad (syntax-error) proposal is handed over to be fixed by hand


class Slider(Static, can_focus=True):
    """A row of stops; click one or use Left/Right (h/l), Home, End."""
    BINDINGS = [("left,h", "step(-1)", "less"), ("right,l", "step(1)", "more"), ("home", "pick(0)", "min"), ("end", "pick(-1)", "max")]
    W = 8  # columns per stop, fewer when they would not fit (see step_width)

    class Changed(Message):
        def __init__(self, slider, value):
            super().__init__()
            self.slider, self.value = slider, value

    def __init__(self, stops, value, **kw):
        super().__init__(**kw)
        self.stops, self.i = stops, stops.index(value)

    @property
    def value(self):
        return self.stops[self.i]

    @property
    def step_width(self):
        return max(1, min(self.W, self.size.width // len(self.stops)))

    def render(self):
        w = self.step_width
        track, labels = Text(), Text()
        for n, s in enumerate(self.stops):
            on = n == self.i
            track.append(("●" if on else "○") + ("─" * (w - 1) if n < len(self.stops) - 1 else ""), style="bold" if on else "dim")
            labels.append(("off" if s == 0 else str(s)).ljust(w), style="bold" if on else "dim")
        return Text("\n").join([track, labels])

    def set(self, value):  # from code: no Changed message
        self.i = self.stops.index(value)
        self.refresh()

    def pick(self, i):
        i = max(0, min(len(self.stops) - 1, i))
        if i != self.i:
            self.i = i
            self.refresh()
            self.post_message(self.Changed(self, self.value))

    def action_step(self, d: int):
        self.pick(self.i + d)

    def action_pick(self, i: int):
        self.pick(i if i >= 0 else len(self.stops) - 1)

    def on_click(self, e):
        self.focus()
        self.pick(e.x // self.step_width)


class SettingsScreen(ModalScreen):
    """Settings. Changes apply at once and are saved."""
    AUTO_FOCUS = ""  # on_mount picks the focus; the automatic one would scroll Close out of view on a small screen
    BINDINGS = [("escape", "close", "close"), ("ctrl+comma", "close", "close"), ("f7", "close", "close")]

    def compose(self) -> ComposeResult:
        with Vertical(id="settings"):
            yield Static("[b]Settings[/b]   [@click=screen.close]Close (Esc)[/]")
            choices = [(m["label"], m["id"]) for m in models()]
            current = self.app.settings["model"]
            yield Static(Text("Model. Switching restarts the model server that Codeling started; it can take a while to load.", style=""))
            self.shown = current if current in [c[1] for c in choices] else choices[0][1]  # what the picker starts on; opening settings must not "change" it
            yield Select(choices, value=self.shown, allow_blank=False, id="model")
            yield Static(Text("Thinking budget (tokens). The model reasons before it acts; you can read it in the \"model is working\" dropdown. "
                              "More is slower, and a small model often rambles. Past the budget it is cut off and told to act. 0 turns thinking off.", style=""))
            yield Slider(THINK_STOPS, self.app.settings["think"], id="think")
            yield Static(Text("Failed attempts before you check a bad proposal. When the model has produced broken code this many times in a row, "
                              "its last attempt is handed to you to fix by hand. 1 means the very first bad proposal.", style=""))
            yield Slider(ATTEMPT_STOPS, self.app.settings["attempts"], id="attempts")
            yield Static(Text("Anthropic API key, for the Claude (cloud) model. Enter checks and saves it in ~/.config/codeling/, not in settings.json.", style=""))
            yield Input(load_key(), password=True, placeholder="sk-ant-...", id="key")
            yield Static(Text(""), id="keystatus")
            yield Static(Text("Tab switches slider, Left/Right or click to change. Esc, F7 or Ctrl+, closes this.", style="dim"))

    def on_mount(self):
        self.query_one("#think").focus(scroll_visible=False)

    async def on_select_changed(self, e):
        if e.select.id == "model" and e.value != self.shown:
            self.shown = e.value
            await self.app.apply_model(e.value)
            self.query_one("#think", Slider).set(self.app.settings["think"])

    async def on_input_submitted(self, e):
        e.stop()
        why = await check_key(e.value)
        if why == "invalid":
            return self.query_one("#keystatus", Static).update(Text("The API refused that key; it was not saved.", style="bold red"))
        save_key(e.value)
        self.query_one("#keystatus", Static).update(Text("Saved." if why is None else "Saved, but Anthropic could not be reached to check it.", style="green"))
        if self.app.settings["model"] in [m["id"] for m in CLOUD_MODELS]:
            await self.app.send(type="model.use", cloud=self.app.settings["model"], key=e.value.strip())

    def revert(self):  # the key popup was cancelled: the picker goes back to the model still in use
        current = self.app.settings["model"]
        ids = [m["id"] for m in models()]
        self.shown = current if current in ids else ids[0]
        self.query_one("#model", Select).value = self.shown

    def on_slider_changed(self, e):
        self.app.settings[e.slider.id] = e.value
        self.app.save_settings()

    def action_close(self):
        self.dismiss()


class SearchScreen(ModalScreen):
    """The / and ? popup. Enter searches (an empty line repeats the last pattern), Esc cancels. Dismisses with the text, or None."""
    BINDINGS = [("escape", "cancel", "cancel")]

    def __init__(self, prefix):
        super().__init__()
        self.prefix = prefix

    def compose(self) -> ComposeResult:
        with Vertical(id="settings"):
            yield Static(Text("Search down (/)" if self.prefix == "/" else "Search up (?)", style="bold"))
            yield Input(id="search", placeholder="regex or text")
            yield Static(Text("Enter to search, then n / N for the next / previous match.", style="dim"))
            yield Static(CANCEL)

    def on_mount(self):
        self.query_one(Input).focus()

    def on_input_submitted(self, e):
        e.stop()
        self.dismiss(e.value)

    def action_cancel(self):
        self.dismiss(None)


class NameScreen(ModalScreen):
    """Asks for a file name. Enter accepts, Esc cancels."""
    BINDINGS = [("escape", "cancel", "cancel")]

    def __init__(self, title, value="", files=()):
        super().__init__()
        self.title_text, self.value, self.files = title, value, list(files)

    def compose(self) -> ComposeResult:
        with Vertical(id="settings"):
            yield Static(Text(self.title_text, style="bold"))
            yield Input(self.value, id="name", placeholder="path/to/file.py", suggester=SuggestFromList(self.files, case_sensitive=True) if self.files else None)
            yield Static(Text("Enter to accept. A name without an extension gets .py.", style="dim"))
            yield Static(CANCEL)

    def on_mount(self):
        self.query_one(Input).focus()
        self.query_one(Input).select_all()  # typing replaces the old name

    def on_input_submitted(self, e):
        e.stop()
        self.dismiss(e.value.strip() or None)

    def action_cancel(self):
        self.dismiss(None)


class KeyScreen(ModalScreen):
    """Asks for the Anthropic API key. Enter checks it with the API; Esc cancels. Dismisses with the key, or None."""
    BINDINGS = [("escape", "cancel", "cancel")]

    def compose(self) -> ComposeResult:
        with Vertical(id="settings"):
            yield Static(Text("Claude needs an Anthropic API key", style="bold"))
            yield Input(password=True, placeholder="sk-ant-...", id="key")
            yield Static(Text("Enter to check and save it (in ~/.config/codeling/).", style="dim"), id="keystatus")
            yield Static(CANCEL)

    def on_mount(self):
        self.query_one(Input).focus()

    async def on_input_submitted(self, e):
        e.stop()
        why = await check_key(e.value)
        if why == "invalid":
            return self.query_one("#keystatus", Static).update(Text("The API refused that key. Try again, or Esc to cancel.", style="bold red"))
        save_key(e.value)
        self.dismiss(e.value.strip())

    def action_cancel(self):
        self.dismiss(None)


class CodelingApp(App):
    CSS = """
    #side {width: 24;} #filter {width: 100%;} #files {height: 1fr;} #filebtns {height: 1;} #filebtns Button {min-width: 5; margin-right: 1;} #main {width: 1fr;}
    #codewrap {height: 1fr;} #code {height: auto; text-wrap: nowrap; text-overflow: clip;}
    #vstatus {height: 1;} Splitter.y {height: 1; background: $panel;} Splitter.x {width: 1; background: $panel;} Splitter:hover {background: $accent;}
    #log {height: 10; border: round gray;} Collapsible {padding: 0; margin: 0;}
    #promptrow {height: 3;} #prompt {width: 1fr;} #editmode {width: 18;} #executor {width: 30;} #stop {width: 8;} #force {width: 16;}
    #settings {width: 80; max-width: 100%; height: auto; max-height: 100%; overflow-y: auto; background: $surface; border: thick $accent; padding: 1;}
    #settings Static {margin-bottom: 1;} Slider {height: 2; margin-bottom: 1;} Slider:focus {background: $boost;}
    #modal {width: 95%; height: 95%; background: $surface; border: thick $accent; padding: 1;}
    #body {height: 1fr;} #modal > #buttons {height: 3;} #stoprun {background: purple; color: white;}
    #plan, #head, #warn {height: auto;}
    #suggest {height: auto; background: $surface;} #suggest #buttons {height: auto;} #suggest Button {margin-right: 1; min-width: 1;}
    #modal > Static {height: auto;} #modal > EditorPane {height: 1fr;} #tweakbtns {height: 3;} #modal #log {height: auto; max-height: 8;}
    ModalScreen {align: center middle;}
    #tapbar {display: none; height: 1;} #tapbar Button {min-width: 1;}
    .-short #log, .-narrow #log {height: 5;}
    .-narrow {
        #side, #sidesplit, Footer {display: none;}
        #tapbar {display: block;}
        #codewrap {overflow-x: auto; scrollbar-size-horizontal: 0;} #code {width: auto; min-width: 100%;}
        #vstatus {height: auto; max-height: 2;}
        #promptrow {layout: grid; grid-size: 2; grid-columns: 18 1fr; grid-rows: auto; height: auto;}
        #prompt {column-span: 2; width: 100%;}
        #promptrow Button, #promptrow Select {width: 100%; height: 1;} #promptrow Button {border: none;}
        #promptrow SelectCurrent {border: none; padding: 0 1 0 0; height: 1;}
        #modal {width: 100%; height: 100%; border: none; padding: 0;}
        #buttons {layout: grid; grid-size: 2; grid-rows: 1; grid-gutter: 1; height: auto;}
        #buttons Button {width: 100%; height: 1; min-width: 1; border: none;}
        #suggest Button {margin-right: 0;}
    }
    """
    HORIZONTAL_BREAKPOINTS = [(0, "-narrow"), (80, "-wide")]  # -narrow: a phone over SSH
    VERTICAL_BREAKPOINTS = [(0, "-short"), (30, "-tall")]
    BINDINGS = [("f2", "mode", "strict/highlight"), ("f3", "audit", "audit"), ("f5", "edit", "edit mode"), Binding("shift+tab", "edit", "edit mode", priority=True, show=False),
                ("ctrl+s", "save", "save"), ("ctrl+o", "open_file", "open file"), ("f4", "batch", "batch mode"), ("f6", "stop", "stop model"), ("f8", "force", "force output"),
                ("f9", "new_session", "new session"), ("f10", "copy_output", "copy output"), ("f7", "settings", "settings"), Binding("ctrl+comma", "settings", "settings", show=False)]  # ctrl+, only reaches terminals that report it; F7 always works

    def __init__(self, url="ws://localhost:8765", settings_path=Path(__file__).resolve().parent.parent / "settings.json", launcher=None, root=None, in_herdr=False):
        super().__init__()
        self.in_herdr, self.reported = in_herdr, None  # reported: the last agent_state() Herdr was told
        self.url, self.ws, self.settings_path, self.launcher, self.root = url, None, Path(settings_path), launcher, root
        self.settings = {"think": 0, "attempts": 2, "model": None, "format": "block", "executor": "local"}  # format: "block" (the model writes a code block) or "tool" (it calls edit_range); think 0: the default model, Qwen, has no thinking mode; model None: the default
        try:
            self.settings |= json.loads(self.settings_path.read_text())
        except (OSError, ValueError):
            pass  # first run, or a damaged file: use the defaults
        if isinstance(self.settings["think"], bool):  # older settings files had an on/off switch
            self.settings["think"] = 1024 if self.settings["think"] else 0
        if self.settings["think"] not in THINK_STOPS:
            self.settings["think"] = 0
        if self.settings["attempts"] not in ATTEMPT_STOPS:
            self.settings["attempts"] = 2
        if self.settings["executor"] not in [v for _, v in EXECUTORS]:
            self.settings["executor"] = "local"
        self.register = []  # yanked lines, shared by every editor
        self.last_search = ("", 1)  # (pattern, direction) of the last / or ?, for n and N
        self.panes: dict[str, EditorPane] = {}
        self.pending_line = None  # (path, line) to put the cursor on once that file has loaded
        self.files: list[str] = []

    def compose(self) -> ComposeResult:
        yield Header()
        with Horizontal():
            with Vertical(id="side"):
                with Horizontal(id="filebtns"):
                    yield Button("+", id="newfile", compact=True, tooltip="New file")
                    yield Button("✎", id="renamefile", compact=True, tooltip="Rename the selected file")
                yield Input(id="filter", placeholder="find file…", compact=True)
                yield OptionList(id="files")
            yield Splitter("#side", "x", 1, id="sidesplit")
            self.main = EditorPane(self.register, main=True, id="main")
            yield self.main
        with Horizontal(id="tapbar"):  # replaces the footer on a narrow screen
            for label, action in [("Open", "open_file"), ("Save", "save"), ("Batch", "batch"), ("Strict", "mode"), ("Settings", "settings"), ("More", "command_palette")]:
                b = Button(label, action=f"app.{action}", compact=True)
                b.styles.width, b.styles.line_pad = len(label) + 1, 0  # without a button's usual padding all six fit in 38 columns
                yield b
        yield Footer()

    def get_system_commands(self, screen):
        yield from super().get_system_commands(screen)
        yield SystemCommand("New file", "Create an empty .py file in the project", self.action_new_file)
        yield SystemCommand("Rename file", "Rename the selected file", self.action_rename_file)
        yield SystemCommand("New session", "Forget the earlier requests the model is shown", self.action_new_session)
        yield SystemCommand("Copy output", "Copy the model's latest output", self.action_copy_output)
        yield SystemCommand("Audit", "Show the audit log", self.action_audit)

    def on_button_pressed(self, e):
        if e.button.id in ("newfile", "renamefile"):
            e.stop()
            (self.action_new_file if e.button.id == "newfile" else self.action_rename_file)()

    def staying(self):
        """True, with a reminder, when the main editor must not move to another file: a suggestion or tweak waits, or a run owns it."""
        if self.main.reviewing():
            return True
        if self.main.job:
            self.main.log_line(Text("A run is using the editor. Stop it (F6, or s on its suggestion) before opening another file.", style="yellow"))
        return bool(self.main.job)

    def action_new_file(self):
        if self.staying():
            return
        self.push_screen(NameScreen("New file"), lambda name: name and asyncio.create_task(self.send(type="file.create", path=name)))

    def action_open_file(self):
        """Ctrl+O: type a project file name; Right (End) accepts the grey completion."""
        self.push_screen(NameScreen("Open file", files=self.files), lambda name: name and asyncio.create_task(self.open_path(name)))

    def goto_ref(self, path, line):
        """Open `path` in the main editor with the cursor on `line` (1-based). The file you are editing is never replaced while it has unsaved changes."""
        main = self.main
        if main.path == path:
            return self.show_line(line)
        if self.staying():
            return
        if main.ed.modified:
            return main.log_line(Text(f"Save {main.path} (Ctrl+S) before opening {path}.", style="yellow"))
        self.pending_line = (path, line)
        asyncio.create_task(self.open_path(path))

    def show_line(self, line):
        ed = self.main.ed
        ed.set_cursor(max(ed.lo, min(ed.hi, line - 1)))
        self.main.redraw()
        self.main.scroll_view("z")

    async def open_path(self, path):
        if self.staying():
            return
        if self.main.ed.modified:
            self.main.log_line(Text("unsaved changes in the previous file were discarded", style="yellow"))
        await self.send(type="file.get", path=path)

    def action_rename_file(self):
        ol = self.screen_stack[0].query_one("#files", OptionList)
        old = str(ol.get_option_at_index(ol.highlighted).prompt) if ol.highlighted is not None else self.main.path
        if not old:
            return self.main.log_line(Text("Select a file in the list first.", style="yellow"))
        self.push_screen(NameScreen(f"Rename {old} to", old), lambda name: name and name != old and asyncio.create_task(self.send(type="file.rename", path=old, new_path=name)))

    def agent_state(self):
        """(state, message) for an agent manager: "working", "blocked" (a proposal or plan waits for the user) or "idle"."""
        if any(p.busy_since is not None for p in self.panes.values()):  # first: the model may be running inside a tweak of a proposal
            return "working", ""
        if any(isinstance(s, PlanScreen) for s in self.screen_stack):
            return "blocked", "Plan to review"
        if waiting := next((p for p in self.panes.values() if p.suggestion or p.scratch), None):
            return "blocked", f"Proposed edit to {waiting.path}"
        return ("working" if self.main.job else "idle"), ""  # a job with nothing running is between two steps

    def report_state(self):
        """Tell Herdr when agent_state() changed. The driver writes it, so it never lands inside a frame."""
        if (now := self.agent_state()) != self.reported:
            finished = now[0] == "idle" and self.reported and self.reported[0] == "working"  # Herdr's "done": a turn ended; it turns idle once seen
            self.reported = now
            self._driver.write(herdr.sequence("done" if finished else now[0], now[1]))

    async def on_mount(self):
        for b in self.query("#filebtns Button, #tapbar Button"):
            b.can_focus = False
        if self.in_herdr:
            self.report_state()  # now: the timer only starts ticking after the daemon is up
            self.set_interval(0.25, self.report_state)
        if self.launcher:  # start the daemon and the model server for the project folder, unless they are already running
            self.launcher.model = self.settings["model"]
            for msg, style in await self.launcher.start():
                self.main.log_line(Text(msg, style=style))
            self.run_worker(self.watch_model())
        for _ in range(100):  # the daemon may still be starting
            try:
                self.ws = await connect(self.url)
                break
            except OSError:
                await asyncio.sleep(0.2)
        else:
            return self.main.log_line(Text(f"can't reach the daemon at {self.url}", style="bold red"))
        self.run_worker(self.listen())
        await self.send(type="files.get")
        if self.settings["model"] in [m["id"] for m in CLOUD_MODELS]:  # the daemon starts on the local model; switch it, or ask for the key
            await self.apply_model(self.settings["model"])
        self.set_interval(0.1, lambda: [p.tick() for p in list(self.panes.values())])

    async def apply_model(self, model_id):
        """The user picked a model in settings: remember it, set a sensible thinking budget for it, and restart our model server with it."""
        entry = next((m for m in models() if m["id"] == model_id), None)
        if entry is None:
            return
        if entry.get("cloud") and (not (key := load_key()) or await check_key(key) == "invalid"):  # no working key yet: ask for it
            def got(k):
                if k:
                    asyncio.create_task(self.apply_model(model_id))
                elif isinstance(self.screen, SettingsScreen):
                    self.screen.revert()
            return self.push_screen(KeyScreen(), got)
        if self.ws:
            await self.send(type="model.use", cloud=model_id if entry.get("cloud") else None, key=load_key() if entry.get("cloud") else None)
        self.settings["model"] = model_id
        if entry["thinks"] and self.settings["think"] == 0:
            self.settings["think"] = 1024  # a thinking model: thinking on
        elif not entry["thinks"]:
            self.settings["think"] = 0  # no thinking mode: the budget would do nothing
        self.save_settings()
        if self.launcher:
            for msg, style in await self.launcher.switch_model(model_id):
                self.main.log_line(Text(msg, style=style))
            self.run_worker(self.watch_model())

    async def ensure_executor(self):
        """Plan mode with a local executor needs the local model server: start it if nothing is serving."""
        if self.launcher and self.settings["executor"] == "local":
            for msg, style in await self.launcher.ensure_local():
                self.main.log_line(Text(msg, style=style))
            if "model" in self.launcher.procs:
                self.run_worker(self.watch_model())

    async def watch_model(self):
        if "model" not in self.launcher.procs:  # one that was already running: nothing to wait for
            return
        why = await self.launcher.model_ready()
        self.main.log_line(Text("model server ready" if why is None else why, style="green" if why is None else "bold red"))

    async def on_unmount(self):
        if self.in_herdr:
            self._driver.write(herdr.sequence("clear"))
        if self.ws:
            await self.ws.close()  # say goodbye properly; otherwise the daemon sees the socket vanish
        if self.launcher:
            self.launcher.stop()  # only what it started

    async def send(self, **m):
        await self.ws.send(json.dumps(m))

    def save_settings(self):
        self.settings_path.write_text(json.dumps(self.settings, indent=2))

    def action_settings(self):
        if not isinstance(self.screen, SettingsScreen):
            self.push_screen(SettingsScreen())

    def check_action(self, action, parameters):  # shift+tab cycles the edit mode only where there is an editor; elsewhere it keeps moving focus
        return False if action == "edit" and self.pane() is None else True

    def pane(self):  # the editor on the screen the user is looking at
        return next(iter(self.screen.query(EditorPane)), None)

    def action_mode(self):
        if p := self.pane():
            p.toggle_mode()

    def action_edit(self):
        if p := self.pane():
            p.cycle_edit()

    def action_batch(self):
        if p := self.pane():
            p.toggle_batch()

    def action_force(self):
        if p := self.pane():
            p.force()

    def action_stop(self):
        if p := self.pane():
            p.stop()

    def action_copy_output(self):
        if p := self.pane():
            ok = p.last_output and clip.copy(p.last_output)
            p.log_line(Text(f"copied the model's output ({len(p.last_output)} chars)" if ok else "nothing to copy" if not p.last_output else "no system clipboard tool found", style="dim"))

    def action_new_session(self):  # forget the earlier questions and proposals the model is shown
        if self.ws:
            asyncio.create_task(self.send(type="session.clear"))
        if p := self.pane():
            p.log_line(Text("New session: the model no longer sees earlier requests.", style="dim"))

    async def action_save(self):
        if (p := self.pane()) and p.scratch and not p.suggestion:
            return p.finish_scratch(True)  # "save" in a scratch copy: on to the review
        if p and p.path and not p.reviewing():
            await p.save()

    async def action_audit(self):
        if p := self.pane():
            await self.send(type="audit.get", ref=p.ref)

    def on_input_changed(self, e):
        if e.input.id == "filter":
            e.stop()
            self.show_files()

    def show_files(self):
        """Fuzzy filter: query chars must appear in order; tighter matches first."""
        q = self.query_one("#filter", Input).value.lower()
        def span(f):
            i, first = -1, None
            for c in q:
                i = f.lower().find(c, i + 1)
                if i < 0:
                    return None
                first = i if first is None else first
            return i - first
        hits = sorted(((span(f), f) for f in self.files), key=lambda x: (x[0] is None, x[0] or 0, x[1])) if q else [(0, f) for f in self.files]
        ol = self.query_one("#files", OptionList)
        ol.clear_options()
        ol.add_options([f for d, f in hits if d is not None])

    async def on_option_list_option_selected(self, e):
        await self.open_path(str(e.option.prompt))

    async def listen(self):
        async for raw in self.ws:
            m = json.loads(raw)
            t = m["type"]
            if t == "hello":
                if self.root and Path(m.get("root", self.root)).resolve() != Path(self.root).resolve():
                    self.main.log_line(Text(f"This daemon serves {m['root']}, not {self.root}. Edits would go to the wrong folder: stop it and restart.", style="bold red"))
                if m["stamp"] != code_stamp():
                    self.main.log_line(Text("The daemon is running older code than what is on disk. Restart it "
                                            "(Ctrl+C, then rerun python -m codeling.daemon ...), or new features will silently not work.", style="bold red"))
            elif t == "created":
                if self.main.reviewing():
                    continue
                if self.main.ed.modified:
                    self.main.log_line(Text("unsaved changes in the previous file were discarded", style="yellow"))
                await self.send(type="file.get", path=m["path"])  # open it
            elif t == "renamed":
                if self.main.sent and self.main.sent[0] == m["path"]:
                    self.main.sent = (m["new_path"], *self.main.sent[1:])
                if self.main.path == m["path"]:
                    self.main.path = m["new_path"]
                    self.main.redraw()
                self.main.log_line(Text(f"renamed {m['path']} -> {m['new_path']}", style="green"))
            elif t == "files":
                self.files = m["files"]
                self.show_files()
            elif t == "file":
                self.main.load(m["path"], m["text"], m["hash"])
                if self.pending_line and self.pending_line[0] == m["path"]:
                    self.show_line(self.pending_line[1])
                self.pending_line = None
                if self.main.job and self.main.job["wait"] == "file":
                    await self.main.do_step()
            elif pane := self.panes.get(m.get("ref")):
                await pane.receive(m)
            elif t == "error":
                self.main.log_line(Text(m["text"], style="red"))


def main():
    """python -m codeling.app [PROJECT_DIR]: starts the daemon and the model server for PROJECT_DIR (default: the current directory), then the UI."""
    root = Path(sys.argv[1] if len(sys.argv) > 1 else ".").resolve()
    if not root.is_dir():
        sys.exit(f"{root} is not a folder")
    launcher = Launcher(root)
    CodelingApp(f"ws://localhost:{launcher.daemon_port}", launcher=launcher, root=root, in_herdr=herdr.inside()).run()


if __name__ == "__main__":
    main()
