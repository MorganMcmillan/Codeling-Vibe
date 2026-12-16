# Codeling-Vibe (throwaway prototype)

Claude-written prototype of ~/projects/Codeling, only to preview the final product. TUI stands in for the phone; the relay is skipped.

```
Textual TUI  <--websocket-->  PC daemon  --stdio-->  MCP tool server (locks, audit)
                                  |
                                  +--> llama-server (SmolLM3)
```

Run (three terminals):
1. `~/bin/llama/llama-server -m ~/.cache/huggingface/hub/models--ggml-org--SmolLM3-3B-GGUF/snapshots/*/SmolLM3-Q4_K_M.gguf --jinja --chat-template-file codeling/smollm3-tools.jinja -c 8192 --port 8080`
2. `cp -r sample_project /tmp/demo && cd /tmp/demo && git init && git add . && git commit -m init && cd -` then `uv run python -m codeling.daemon /tmp/demo`
3. `uv run python -m codeling.app`

Use: pick a file, up/down + shift+up/down to select lines, F2 strict/highlight, type a prompt, Enter. Review the diff: Approve / Tweak / Deny. Approved edits commit to `codeling/scratch`. F3 shows the audit log.

Tests: `uv run pytest` (lock cases, MCP tools, TUI flow with a fake model).

Goal script (one function locked at a time, model adds a debug print, auto-approve, strict check):
`PYTHONPATH=. uv run python scripts/debug_prints.py /tmp/work` (needs llama-server running).

What it took to make SmolLM3-3B do this reliably: thinking off (`/no_think` + `enable_thinking=false`, else reasoning eats the token budget and replies are empty); the locked code goes in the prompt; the lock, not the model, picks file and lines; text-call fallback parser; and small tools (`insert_at_top`, `insert_after` with exact anchor text) instead of asking it to retype whole functions. Syntax check uses `compile()`. The jinja was not changed.

Each prompt adds a "model is working..." dropdown to the log (spinner in its title). Click it to watch the model's output stream in live; it stays in the log afterwards. `scripts/repro.py WORKDIR START END 'prompt' [think] [edit]` replays one prompt through the daemon and prints every event.

Edit mode (button next to the prompt, or F5) cycles REPLACE / INSERT / DELETE and limits which tools the model gets: `edit_range` / `insert_after` (a list of insertions in one call) / `delete_lines`. A replace that cuts a 3+ line lock to under half its size shows a WARNING in the proposal popup suggesting INSERT. Up/Down in the prompt walk through earlier prompts, so after an error press Up then Enter to retry.

The daemon is a separate process: restart it after any backend code change (the TUI warns in the log if it is running older code than what is on disk).

## Editor (Vim-flavoured)
Normal mode: arrows/`hjkl` move, `w`/`e`/`b` word motions, `g` first line, `G` last line, `{`/`}` previous/next blank line, `>`/`<` indent/unindent the highlighted lines by 4, `v` highlights the paragraph under the cursor, `V` the whole file (in a tweak, the whole proposal), and the mouse or shift+arrows highlight any lines (a visual-line selection; the cursor line is always highlighted). On the highlighted lines: `d` delete, `c` change (delete, then insert mode), `y` yank, `p` paste below, `P` paste above, `o`/`O` open a new line below/above and start typing. `d` and `c` never touch the register; `y` copies to the system clipboard (via `pyperclip`; needs xclip/xsel/wl-clipboard on Linux) and `p`/`P` paste from it, below/above the highlight, always as whole lines. If no clipboard tool works, an in-app register is used instead. `i I a A` enter insert mode (Esc leaves it). Enter jumps to the prompt, Esc comes back. Ctrl+S saves (a user save may contain a syntax error, with a warning). F2 strict/highlight, F5 edit mode, F3 audit, F6 stops the model (also the Stop button).

## Proposals and tweaks
Approving applies the text to the buffer, saves it and commits to `codeling/scratch`. Tweak opens a sub-view: the same editor, limited to the proposed lines, where you can edit by hand or highlight lines and prompt the model; that gives a new proposal you can approve (into the sub-view), deny or tweak again, as deep as you like. "Use this" hands the result up one level. If the model fails twice in a row and its last attempt had a syntax error, that attempt is handed to you as MALFORMED: Approve is disabled until it compiles.

In the proposal popup: Enter approves, Space tweaks, Esc denies; the body scrolls (wheel, arrows, PageUp/PageDown) and the buttons stay pinned below it. Enter on a malformed proposal does nothing but warn.

Settings: F7 or Ctrl+, (many terminals do not report Ctrl+, so F7 is the reliable one) opens a menu; for now it has one switch, model thinking (off by default). It is saved to `settings.json` in this folder. With thinking on, the reasoning streams into the "model is working" dropdown in dim italics, and a tool call the model wrote inside its reasoning is picked up instead of being lost.

Thinking: a budget slider in settings (F7): 0 (off), 256, 512, 1024 (default), 2048 or 4096 tokens, saved in `settings.json`. The chat template (`codeling/smollm3-tools.jinja`) always opens the model's `<think>` block, so thinking cannot be skipped, even right after a tool result. The model gets that many tokens of thinking; past that the stream is cut and the model is handed its own notes and told to call the tool, so a rambling 3B model still acts. An edit that repeats an import already in the file is rejected with a clear reason.
`scripts/sqlite_migrate.py WORKDIR [MODEL_URL]` is the end-to-end check: it migrates the demo from JSON to SQLite one locked region at a time (needs a running model server).

Force output: while the model is working, the "Force output" button (or F8) cuts its thinking short; it is handed its notes and told to call the tool now. Use it when you can see in the dropdown that the thinking is already right.

Context: besides the locked lines, the model is shown a read-only block built from the editor's buffer: the top of the file (imports and constants, up to 12 lines) and a one-line outline of the other definitions (up to 20). It deliberately does not see the lines right next to the lock, because the model copies those into its edit.

Indentation: the model is bad at it, so a replacement is shifted as a whole until its first line matches the indentation of the first non-blank line it replaces (the proposal says `[re-indented +4]`). If the shifted text is not valid Python but the text as written is, the text as written is used. Spaces only; other file types are left alone.

Files: the `+` above the file list creates a new `.py` file (a name without an extension gets `.py`; folders in the path are made) and opens it; the pencil renames the highlighted file (or the open one). Both are also in the command palette (Ctrl+P: "New file", "Rename file"). In a git repo each is committed on `codeling/scratch`, like a save. Needs a daemon restart.
