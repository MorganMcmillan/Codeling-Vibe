"""Light Vim-style editing state, with no UI. Rows are 0-based and lines carry no newline.
Highlighted lines (anchor..row) act as a visual-line selection: d deletes, c changes, y yanks them; p pastes below them.
d and c never touch the register; p/P paste it below/above the selection. The window limits which rows can be seen and edited (used by tweak sub-views)."""


import re


def _cls(c):  # character class for w / e
    return 0 if c.isspace() else 1 if (c.isalnum() or c == "_") else 2


class Editor:
    def __init__(self, lines, window=None, register=None):
        self.lines = list(lines) or [""]
        self.lo, self.hi = window or (0, len(self.lines) - 1)
        self.row = self.anchor = self.lo
        self.col = 0
        self.mode = "normal"  # normal | insert
        self.register = register if register is not None else []  # shared between editors; holds yanked lines
        self.yanked = None  # set by y so the UI can mirror it to the terminal clipboard
        self.saved = list(self.lines)

    # --- state ---
    def text(self):
        return "".join(l + "\n" for l in self.lines)

    @property
    def window(self):
        return (self.lo, self.hi)

    @property
    def modified(self):
        return self.lines != self.saved

    def mark_saved(self):
        self.saved = list(self.lines)

    def sel(self):
        return min(self.anchor, self.row), max(self.anchor, self.row)

    def _line(self):
        return self.lines[self.row]

    def _fix(self):
        self.row = max(self.lo, min(self.hi, self.row))
        self.anchor = max(self.lo, min(self.hi, self.anchor))
        n = len(self._line())
        self.col = max(0, min(self.col, n if self.mode == "insert" else max(n - 1, 0)))

    def set_cursor(self, row, col=0, extend=False):
        self.row = row
        self.col = col
        if not extend:
            self.anchor = max(self.lo, min(self.hi, row))
        self._fix()

    # --- motions ---
    def _rows(self, d, extend):
        self.row += d
        if not extend:
            self.anchor = max(self.lo, min(self.hi, self.row))
        self._fix()

    def _word_fwd(self):
        r, c, line = self.row, self.col, self._line()
        if c < len(line) and _cls(line[c]):
            k = _cls(line[c])
            while c < len(line) and _cls(line[c]) == k:
                c += 1
        while True:
            while c < len(line) and _cls(line[c]) == 0:
                c += 1
            if c < len(line):
                break
            if r >= self.hi:
                c = max(len(line) - 1, 0)
                break
            r += 1
            line, c = self.lines[r], 0
            if not line:  # Vim stops on an empty line
                break
        self.row, self.col = r, c

    def _word_end(self):
        r, c, line = self.row, self.col + 1, self._line()
        while True:
            while c < len(line) and _cls(line[c]) == 0:
                c += 1
            if c < len(line):
                break
            if r >= self.hi:
                self.col = max(len(self._line()) - 1, 0)
                return
            r += 1
            line, c = self.lines[r], 0
        k = _cls(line[c])
        while c + 1 < len(line) and _cls(line[c + 1]) == k:
            c += 1
        self.row, self.col = r, c

    def _word_back(self):
        r, c, line = self.row, self.col, self._line()
        while True:
            c -= 1
            if c < 0:  # off the start of the line: continue at the end of the previous one
                if r <= self.lo:
                    self.row, self.col = r, 0
                    return
                r -= 1
                line, c = self.lines[r], len(line := self.lines[r])
                if not line:  # Vim stops on an empty line
                    self.row, self.col = r, 0
                    return
                continue
            if _cls(line[c]):
                break
        k = _cls(line[c])
        while c > 0 and _cls(line[c - 1]) == k:
            c -= 1
        self.row, self.col = r, c

    def _goto(self, row, first_nonblank=False):  # a jump: like up/down it drops the highlight, and it stays inside the window
        self.row = self.anchor = row
        self.col = 0
        self._fix()
        if first_nonblank:
            line = self._line()
            self.col = len(line) - len(line.lstrip())
            self._fix()

    def _paragraph(self, d):  # { and }: to the previous/next blank line, or the first/last line when there is none
        r, blank = self.row, lambda i: not self.lines[i].strip()
        while self.lo <= r + d <= self.hi and blank(r):  # on a blank run: leave it first
            r += d
        while self.lo <= r + d <= self.hi and not blank(r):
            r += d
        self._goto(r)

    def _word(self, motion):  # w, e, b: crossing to another row drops a stale highlight, like moving up/down does
        start = self.row
        motion()
        if self.row != start:
            self.anchor = self.row
        self._fix()

    def search(self, pattern, d=1):
        """/ and ? (d=1 or -1): jump to the next match of the regex (plain text if it is not a valid regex), wrapping inside the window. Returns whether one was found."""
        try:
            rx = re.compile(pattern)
        except re.error:
            rx = re.compile(re.escape(pattern))
        hits = [(r, m.start()) for r in range(self.lo, self.hi + 1) for m in rx.finditer(self.lines[r])]
        after = [h for h in hits if (h > (self.row, self.col)) == (d > 0) and h != (self.row, self.col)]
        if not (after or hits):
            return False
        r, c = (min(after) if d > 0 else max(after)) if after else (hits[0] if d > 0 else hits[-1])  # none further on: wrap around
        self._goto(r)
        self.col = c
        self._fix()
        return True

    # --- edits on the highlighted lines ---
    def _delete_rows(self, lo, hi):
        del self.lines[lo : hi + 1]
        self.hi -= hi - lo + 1
        if self.hi < self.lo:  # the whole window went away; keep one empty line so there is something to edit
            self.lines.insert(lo, "")
            self.hi = self.lo

    def _enter_insert(self, col):
        self.mode = "insert"
        self.anchor = self.row
        self.col = col
        self._fix()

    # --- dispatcher ---
    def key(self, key, char=None):
        """key: a Textual key name (up, escape, enter, ...); char: the printable character, if any. Returns True if handled."""
        return self._insert_key(key, char) if self.mode == "insert" else self._normal_key(key, char)

    def _normal_key(self, key, char):
        """Processes a key in normal mode"""
        ch = char or key
        lo, hi = self.sel()
        if key in ("up", "shift+up") or ch in ("k", "K"):  # shift+k arrives as the character "K"
            self._rows(-1, key == "shift+up" or ch == "K")
        elif key in ("down", "shift+down") or ch in ("j", "J"):
            self._rows(1, key == "shift+down" or ch == "J")
        elif key == "pageup":
            self._rows(-20, False)
        elif key == "pagedown":
            self._rows(20, False)
        elif key == "left" or ch == "h":
            self.col -= 1
            self._fix()
        elif key == "right" or ch == "l":
            self.col += 1
            self._fix()
        elif ch == "w":
            self._word(self._word_fwd)
        elif ch == "e":
            self._word(self._word_end)
        elif ch == "b":
            self._word(self._word_back)
        elif ch == "g":  # (plain g, not Vim's gg) the first line
            self._goto(self.lo, True)
        elif ch == "G":
            self._goto(self.hi, True)
        elif ch == "{":
            self._paragraph(-1)
        elif ch == "}":
            self._paragraph(1)
        elif ch == "v":  # highlight the paragraph under the cursor (a run of blank or non-blank lines, like Vim's vip); with a highlight, grow it
            def run_end(r):  # last row of the run of blank or non-blank lines containing r
                while r < self.hi and bool(self.lines[r + 1].strip()) == bool(self.lines[r].strip()):
                    r += 1
                return r

            a = min(self.anchor, self.row)
            b = max(self.anchor, self.row)
            if a == b:  # nothing highlighted yet: start with the run under the cursor
                while a > self.lo and bool(self.lines[a - 1].strip()) == bool(self.lines[a].strip()):
                    a -= 1
                b = run_end(b)
            elif run_end(b) > b:  # a paragraph only partly covered: finish it
                b = run_end(b)
            elif b < self.hi:  # fully covered: add the next run, and the paragraph after a blank one
                b = run_end(b + 1)
                if not self.lines[b].strip() and b < self.hi:
                    b = run_end(b + 1)
            self.anchor, self.row = a, b
            self._fix()
        elif ch == "V":  # highlight everything: the whole file, or the whole proposal inside a tweak view
            self.anchor, self.row = self.lo, self.hi
            self._fix()
        elif key == "escape":
            self.anchor = self.row
        elif ch == "i":
            self._enter_insert(self.col)
        elif ch == "a":
            self._enter_insert(self.col + 1)
        elif ch == "I":
            line = self._line()
            self._enter_insert(len(line) - len(line.lstrip()))
        elif ch == "A":
            self._enter_insert(len(self._line()))
        elif ch in ("o", "O"):  # open a new line below / above the highlighted lines and start typing on it
            at = hi + 1 if ch == "o" else lo
            ref = self.lines[hi if ch == "o" else lo]
            indent = ref[: len(ref) - len(ref.lstrip())] + ("    " if ch == "o" and ref.rstrip().endswith(":") else "")
            self.lines.insert(at, indent)
            self.hi += 1
            self.row = at
            self._enter_insert(len(indent))
        elif ch in (">", "<"):  # shift the highlighted lines one step (4 spaces); blank lines stay empty
            for i in range(lo, hi + 1):
                s = self.lines[i]
                if s.strip():
                    self.lines[i] = "    " + s if ch == ">" else s[min(4, len(s) - len(s.lstrip(" "))):]
            self._fix()
        elif ch == "y":
            self.register[:] = self.lines[lo : hi + 1]
            self.yanked = "\n".join(self.register)
            self.anchor = self.row
        elif ch == "d":
            self._delete_rows(lo, hi)
            self.row = self.anchor = min(lo, self.hi)
            self._fix()
        elif ch == "c":
            first = self.lines[lo]
            indent = first[: len(first) - len(first.lstrip())]
            self.lines[lo : hi + 1] = [indent]
            self.hi -= hi - lo
            self.row = lo
            self._enter_insert(len(indent))
        elif ch in ("p", "P"):  # p pastes below the highlighted lines, P above them
            if self.register:
                at = hi + 1 if ch == "p" else lo
                self.lines[at:at] = self.register
                self.hi += len(self.register)
                self.row = self.anchor = at
                line = self._line()
                self.col = len(line) - len(line.lstrip())
                self._fix()
        else:
            return False
        return True

    def _insert_key(self, key, char):
        """Processes a key in insert mode"""
        line = self._line()
        if key == "escape":
            self.mode = "normal"
            self.col -= 1
        elif char and char.isprintable():
            self.lines[self.row] = line[: self.col] + char + line[self.col :]
            self.col += 1
        elif key == "tab":
            self.lines[self.row] = line[: self.col] + "    " + line[self.col :]
            self.col += 4
        elif key == "enter":
            head, tail = line[: self.col], line[self.col :]
            indent = line[: len(line) - len(line.lstrip())] + ("    " if head.rstrip().endswith(":") else "")
            self.lines[self.row] = head
            self.lines.insert(self.row + 1, indent + tail)
            self.hi += 1
            self.row += 1
            self.col = len(indent)
        elif key == "backspace":
            if self.col > 0:
                self.lines[self.row] = line[: self.col - 1] + line[self.col :]
                self.col -= 1
            elif self.row > self.lo:
                prev = self.lines[self.row - 1]
                self.lines[self.row - 1 : self.row + 1] = [prev + line]
                self.row -= 1
                self.hi -= 1
                self.col = len(prev)
        elif key == "delete":
            if self.col < len(line):
                self.lines[self.row] = line[: self.col] + line[self.col + 1 :]
            elif self.row < self.hi:
                self.lines[self.row : self.row + 2] = [line + self.lines[self.row + 1]]
                self.hi -= 1
        elif key == "left":
            self.col -= 1
        elif key == "right":
            self.col += 1
        elif key == "up":
            self.row -= 1
        elif key == "down":
            self.row += 1
        else:
            return False
        self.anchor = self.row
        self._fix()
        return True
