from codeling.vim import Editor

SRC = ["def f(a):", "    x = a + 1", "    return x", "", "def g():", "    pass"]


def press(ed, *keys):
    for k in keys:
        ed.key(k, k if len(k) == 1 else None)


def test_hjkl_w_e():
    ed = Editor(["foo bar.baz  qux"])
    press(ed, "w"); assert ed.col == 4          # start of "bar"
    press(ed, "w"); assert ed.col == 7          # the "." is its own word
    press(ed, "e"); assert ed.col == 10                         # end of "baz"
    ed.set_cursor(0, 0); press(ed, "e"); assert ed.col == 2   # end of "foo"
    press(ed, "l"); assert ed.col == 3
    press(ed, "h", "h"); assert ed.col == 1
    ed2 = Editor(SRC); press(ed2, "j", "j"); assert ed2.row == 2
    press(ed2, "k"); assert ed2.row == 1


def test_w_crosses_lines_and_stops_at_blank():
    ed = Editor(SRC)
    ed.set_cursor(2, 4); press(ed, "w"); assert (ed.row, ed.col) == (2, 11)   # "x" in "return x"
    press(ed, "w"); assert (ed.row, ed.col) == (3, 0)                       # next line is blank: stop there
    ed = Editor(["a", "", "b"]); press(ed, "w"); assert (ed.row, ed.col) == (1, 0)


def test_shift_arrows_highlight_then_d_deletes_without_touching_register():
    ed = Editor(SRC, register=["keep"])
    ed.key("shift+down"); assert ed.sel() == (0, 1)
    press(ed, "d")
    assert ed.lines == ["    return x", "", "def g():", "    pass"]
    assert ed.register == ["keep"] and ed.yanked is None   # d is not a yank


def test_v_highlights_the_paragraph_and_V_the_whole_file():
    ed = Editor(SRC); ed.set_cursor(1); press(ed, "v"); assert ed.sel() == (0, 2)  # the lines up to the blank one
    press(ed, "y"); assert ed.register == SRC[:3] and ed.yanked == "\n".join(SRC[:3])
    ed.set_cursor(5); press(ed, "v"); assert ed.sel() == (4, 5)
    ed.set_cursor(3); press(ed, "v"); assert ed.sel() == (3, 3)  # on a blank line: that run of blanks
    press(ed, "V"); assert ed.sel() == (0, len(SRC) - 1)
    press(ed, "d"); assert ed.lines == [""]
    ed = Editor(SRC, window=(1, 5)); ed.set_cursor(1); press(ed, "V")
    assert ed.sel() == (1, 5)  # in a tweak view "the whole file" is the proposal
    ed.key("escape"); ed.set_cursor(2); press(ed, "v"); assert ed.sel() == (1, 2)  # a paragraph stops at the window edge


def test_v_on_a_highlight_grows_it_paragraph_by_paragraph():
    ed = Editor(SRC); ed.set_cursor(1); press(ed, "v"); assert ed.sel() == (0, 2)
    press(ed, "v"); assert ed.sel() == (0, 5)  # the blank line and the next paragraph
    press(ed, "v"); assert ed.sel() == (0, 5)  # end of file: nothing more
    ed = Editor(SRC); ed.key("shift+down"); press(ed, "v"); assert ed.sel() == (0, 2)  # finishes a partial paragraph
    ed = Editor(SRC, window=(0, 4)); ed.set_cursor(1); press(ed, "v", "v"); assert ed.sel() == (0, 4)  # stops at the window edge


def test_c_replaces_lines_and_enters_insert_keeping_indent():
    ed = Editor(SRC); ed.set_cursor(1); ed.key("shift+down")
    press(ed, "c")
    assert ed.mode == "insert" and ed.lines[1] == "    " and ed.col == 4 and len(ed.lines) == 5
    press(ed, "o", "k"); assert ed.lines[1] == "    ok"
    ed.key("escape"); assert ed.mode == "normal" and ed.col == 5
    assert ed.register == []                                # c did not copy either


def test_p_pastes_register_below_selection():
    reg = ["# new", "y = 2"]
    ed = Editor(SRC, register=reg); ed.set_cursor(1); press(ed, "p")
    assert ed.lines[2:4] == ["# new", "y = 2"] and ed.row == 2 and ed.hi == len(SRC) + 1


def test_i_I_a_A_entry_points():
    ed = Editor(["    abc"]); ed.set_cursor(0, 5)
    press(ed, "i"); assert (ed.mode, ed.col) == ("insert", 5); ed.key("escape")
    ed.set_cursor(0, 5); press(ed, "a"); assert ed.col == 6; ed.key("escape")
    ed.set_cursor(0, 6); press(ed, "I"); assert ed.col == 4; ed.key("escape")
    ed.set_cursor(0, 0); press(ed, "A"); assert ed.col == 7


def test_insert_enter_backspace_autoindent():
    ed = Editor(["if x:"]); press(ed, "A")
    ed.key("enter"); assert ed.lines == ["if x:", "    "] and ed.row == 1
    press(ed, "p", "a", "s", "s")
    assert ed.lines[1] == "    pass"
    ed.key("backspace"); assert ed.lines[1] == "    pas"
    ed2 = Editor(["ab", "cd"]); ed2.set_cursor(1, 0); press(ed2, "i"); ed2.key("backspace")
    assert ed2.lines == ["abcd"] and ed2.col == 2


def test_window_confines_cursor_and_edits():
    ed = Editor(SRC, window=(1, 2))
    assert ed.row == 1
    press(ed, "k"); assert ed.row == 1
    press(ed, "j", "j", "j"); assert ed.row == 2
    ed.set_cursor(1); ed.key("shift+down"); press(ed, "d")          # delete the whole window
    assert ed.lines == [SRC[0], "", *SRC[3:]] and ed.window == (1, 1)  # one blank line is left to edit
    ed = Editor(SRC, window=(1, 2)); press(ed, "A"); ed.key("enter")
    assert ed.window == (1, 3)


def test_modified_flag_and_text():
    ed = Editor(SRC); assert not ed.modified
    press(ed, "d"); assert ed.modified
    ed.mark_saved(); assert not ed.modified and ed.text().endswith("\n")


def test_capital_P_pastes_above_the_selection():
    ed = Editor(SRC, register=["# above"]); ed.set_cursor(1); ed.key("shift+down")  # rows 1-2 highlighted
    press(ed, "P")
    assert ed.lines[1] == "# above" and ed.lines[2] == SRC[1] and ed.row == 1 and ed.hi == len(SRC)
    ed = Editor(SRC, register=["a", "b"], window=(2, 3)); press(ed, "P")  # at the window's top edge it stays inside the window
    assert ed.lines[2:4] == ["a", "b"] and ed.window == (2, 5)


def test_o_and_O_open_lines_below_and_above_and_start_insert():
    ed = Editor(SRC); ed.set_cursor(1)
    press(ed, "o")
    assert ed.lines[:4] == [SRC[0], SRC[1], "    ", SRC[2]] and (ed.row, ed.col, ed.mode) == (2, 4, "insert")
    press(ed, "o", "k"); assert ed.lines[2] == "    ok"
    ed.key("escape")
    ed.set_cursor(1); press(ed, "O")                      # above row 1, same indent as it
    assert ed.lines[1] == "    " and ed.lines[2] == SRC[1] and ed.row == 1 and ed.mode == "insert"
    assert ed.hi == len(SRC) - 1 + 2


def test_o_indents_after_a_colon_and_uses_the_highlight_edges():
    ed = Editor(SRC); press(ed, "o")                      # row 0 is "def f(a):", so the new line is the body
    assert ed.lines[1] == "    " and ed.col == 4
    ed.key("escape")
    ed = Editor(SRC); ed.key("shift+down"); ed.key("shift+down")  # rows 0-2 highlighted
    press(ed, "o"); assert ed.row == 3 and ed.lines[3] == "    "      # below the LAST highlighted row
    ed.key("escape")
    ed.set_cursor(1); ed.key("shift+down"); press(ed, "O"); assert ed.row == 1  # above the FIRST highlighted row


def test_o_stays_inside_the_window():
    ed = Editor(SRC, window=(1, 2)); ed.set_cursor(2); press(ed, "o")
    assert ed.window == (1, 3) and ed.row == 3
    ed.key("escape")
    ed.set_cursor(1); press(ed, "O")
    assert ed.window == (1, 4) and ed.row == 1 and ed.lo == 1


def test_b_moves_back_by_words():
    ed = Editor(["foo bar.baz  qux"]); ed.set_cursor(0, 15)
    got = []
    for _ in range(6):
        press(ed, "b"); got.append(ed.col)
    assert got == [13, 8, 7, 4, 0, 0]            # qux, baz, ".", bar, foo, then it stays at the start
    ed.set_cursor(0, 6); press(ed, "b"); assert ed.col == 4   # from the middle of a word: to its start


def test_b_crosses_lines_and_stops_on_blank_lines_and_window_edge():
    ed = Editor(SRC); ed.set_cursor(2, 4)         # the "r" of "return"
    press(ed, "b"); assert (ed.row, ed.col) == (1, 12)       # last word of the line above
    press(ed, "b"); assert (ed.row, ed.col) == (1, 10)
    ed = Editor(["a", "", "b"]); ed.set_cursor(2, 0)
    press(ed, "b"); assert (ed.row, ed.col) == (1, 0)        # the empty line
    press(ed, "b"); assert (ed.row, ed.col) == (0, 0)
    ed = Editor(SRC, window=(1, 2)); ed.set_cursor(1, 4); press(ed, "b")
    assert (ed.row, ed.col) == (1, 0)                         # stops at the top edge of the window instead of leaving it


def test_word_motions_that_change_row_drop_the_highlight():
    ed = Editor(SRC); ed.set_cursor(1); ed.key("shift+down")  # rows 1-2 highlighted, cursor on 2
    ed.set_cursor(2, 4, extend=True); press(ed, "b")           # moves up to row 1
    assert ed.row == 1 and ed.sel() == (1, 1)


def test_shift_j_and_k_extend_the_highlight_like_shift_arrows():
    ed = Editor(SRC); ed.set_cursor(2); press(ed, "J", "J"); assert ed.sel() == (2, 4)
    ed = Editor(SRC); ed.set_cursor(2); press(ed, "K"); assert ed.sel() == (1, 2)
    ed = Editor(SRC); ed.set_cursor(2); press(ed, "j", "k"); assert ed.sel() == (2, 2)  # plain j/k still just move
    for a, b in (("J", "shift+down"), ("K", "shift+up")):  # exactly what the arrows do
        x, y = Editor(SRC), Editor(SRC)
        x.set_cursor(3); y.set_cursor(3)
        press(x, a, a); press(y, b, b)
        assert (x.sel(), x.row) == (y.sel(), y.row)


PARAS = ["a", "b", "", "", "c", "d", "e", "", "f"]  # paragraphs at rows 0-1, 4-6, 8; blank rows 2, 3, 7


def test_g_and_G_jump_to_the_first_and_last_line_and_drop_the_highlight():
    ed = Editor(["x", "    y", "    z"]); ed.set_cursor(1); ed.key("shift+down")
    press(ed, "G"); assert (ed.row, ed.col, ed.sel()) == (2, 4, (2, 2))  # first non-blank, highlight gone
    press(ed, "g"); assert (ed.row, ed.col, ed.sel()) == (0, 0, (0, 0))
    ed = Editor(SRC, window=(1, 4)); press(ed, "G"); assert ed.row == 4   # inside a tweak: its own first/last line
    press(ed, "g"); assert ed.row == 1


def test_braces_jump_between_blank_lines_like_vim():
    ed = Editor(PARAS); ed.set_cursor(0)
    got = []
    for _ in range(4):
        press(ed, "}"); got.append(ed.row)
    assert got == [2, 7, 8, 8]            # blank, blank, then the end of the file (no blank after the last paragraph)
    got = []
    for _ in range(5):
        press(ed, "{"); got.append(ed.row)
    assert got == [7, 3, 0, 0, 0]         # from "f": the blank above, then skip the blank run, ... the start of the file
    ed = Editor(PARAS); ed.set_cursor(2); press(ed, "}"); assert ed.row == 7  # on a blank run: skip it and the next paragraph
    ed = Editor(PARAS); ed.set_cursor(5); ed.key("shift+down"); press(ed, "}")
    assert ed.row == 7 and ed.sel() == (7, 7)
    ed = Editor(PARAS, window=(4, 6)); ed.set_cursor(5); press(ed, "}"); assert ed.row == 6  # stops at the window edge


def test_greater_and_less_than_shift_the_highlighted_lines():
    ed = Editor(SRC); ed.set_cursor(0); ed.key("shift+down"); ed.key("shift+down")  # rows 0-2
    press(ed, ">")
    assert ed.lines[:4] == ["    def f(a):", "        x = a + 1", "        return x", ""]  # the blank line stays empty
    assert ed.lines[4] == SRC[4] and ed.sel() == (0, 2) and ed.mode == "normal" and ed.modified
    press(ed, "<")
    assert ed.lines[:3] == SRC[:3] and ed.lines[3] == ""  # one step back is the original
    press(ed, "<"); assert ed.lines[:3] == ["def f(a):", "x = a + 1", "return x"]  # the def has nothing to remove; the body loses its 4
    ed = Editor(["  a", "      b"]); ed.key("shift+down"); press(ed, "<")
    assert ed.lines == ["a", "  b"]  # removes up to 4 spaces, never more than there are
    ed = Editor(SRC, window=(4, 5)); ed.set_cursor(4); press(ed, ">"); assert ed.lines[4] == "    def g():" and ed.lines[5] == SRC[5]  # only the highlighted line


def test_search_moves_to_matches_in_both_directions_and_wraps():
    e = Editor(["def a():", "    x = 1", "def b():", "    x = 2"])
    assert e.search("x") and (e.row, e.col) == (1, 4)
    assert e.search("x") and e.row == 3
    assert e.search("x") and e.row == 1  # wrapped
    assert e.search("x", -1) and e.row == 3  # backwards wraps too
    assert e.search("def", -1) and (e.row, e.col) == (2, 0)
    assert e.search("(") and (e.row, e.col) == (2, 5)  # not a valid regex: searched as plain text
    assert not e.search("zzz") and e.row == 2
