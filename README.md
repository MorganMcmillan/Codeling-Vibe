# Codeling-Vibe (throwaway prototype)

Claude-written prototype of ~/projects/Codeling, only to preview the final product. TUI stands in for the phone; the relay is skipped.

```
Textual TUI  <--websocket-->  PC daemon  --stdio-->  MCP tool server (locks, audit)
                                  |
                                  +--> llama-server (SmolLM3)
```

Run: `uv run python -m codeling.app [PROJECT_DIR]` (default: the current directory). The TUI starts the daemon (port 8765) and the model server (port 8080) itself and stops them when you quit, so quitting and running it again restarts everything. A server that is already running on a port is reused and never stopped; the TUI warns if a reused daemon serves a different folder. Their logs are in a `codeling-*` folder in your temp directory (the path is printed in the log pane). To try the demo: `cp -r sample_project /tmp/demo && uv run python -m codeling.app /tmp/demo`.

Models: the default is Qwen2.5-Coder-7B-Instruct (Q4_K_M; llama-server fetches it from Hugging Face the first time). The settings screen (F7) has a model picker listing it plus every `.gguf` in your Hugging Face cache (SmolLM3 gets its chat template from this folder automatically). Picking one restarts the model server that Codeling started and sets a fitting thinking budget (0 for a model without a thinking mode, 1024 for one with). A model server you started yourself is never touched, and the picker then says so. Environment: `CODELING_LLAMA` (the llama-server binary; default `llama-server` on PATH, else `~/bin/llama/llama-server`) and `CODELING_LLAMA_ARGS` (all llama-server arguments except `--port`; adds a "custom" model that becomes the default). By hand, as before: `uv run python -m codeling.daemon ROOT` and `llama-server ... --port 8080`.

Use: pick a file, up/down + shift+up/down to select lines, F2 strict/highlight, type a prompt, Enter. Review the diff: Approve / Tweak / Deny. Approved edits commit to `codeling/scratch`. F3 shows the audit log.

Tests: `uv run pytest` (lock cases, MCP tools, TUI flow with a fake model).

Goal script (one function locked at a time, model adds a debug print, auto-approve, strict check):
`PYTHONPATH=. uv run python scripts/debug_prints.py /tmp/work` (needs llama-server running).

What it took to make SmolLM3-3B do this reliably: thinking off (`/no_think` + `enable_thinking=false`, else reasoning eats the token budget and replies are empty); the locked code goes in the prompt; the lock, not the model, picks file and lines; text-call fallback parser; and small tools (`insert_at_top`, `insert_after` with exact anchor text) instead of asking it to retype whole functions. Syntax check uses `compile()`. The jinja was not changed.

Each prompt adds a "model is working..." dropdown to the log (spinner in its title). Click it to watch the model's output stream in live; it stays in the log afterwards. `scripts/repro.py WORKDIR START END 'prompt' [think] [edit]` replays one prompt through the daemon and prints every event.

Edit mode (button next to the prompt, or F5) cycles REPLACE / INSERT / DELETE / ASK and limits which tools the model gets: `edit_range` / `insert_after` (a list of insertions in one call) / `delete_lines`. A replace that cuts a 3+ line lock to under half its size shows a WARNING in the proposal popup suggesting INSERT. Up/Down in the prompt walk through earlier prompts, so after an error press Up then Enter to retry.

The daemon is a separate process: restart it after any backend code change (the TUI warns in the log if it is running older code than what is on disk).

## Editor (Vim-flavoured)
Normal mode: arrows/`hjkl` move, `w`/`e`/`b` word motions, `g` first line, `G` last line, `{`/`}` previous/next blank line, `>`/`<` indent/unindent the highlighted lines by 4, `v` highlights the paragraph under the cursor, `V` the whole file (in a tweak, the whole proposal), and the mouse or shift+arrows highlight any lines (a visual-line selection; the cursor line is always highlighted). On the highlighted lines: `d` delete, `c` change (delete, then insert mode), `y` yank, `p` paste below, `P` paste above, `o`/`O` open a new line below/above and start typing. `d` and `c` never touch the register; `y` copies to the system clipboard (via `pyperclip`; needs xclip/xsel/wl-clipboard on Linux) and `p`/`P` paste from it, below/above the highlight, always as whole lines. If no clipboard tool works, an in-app register is used instead. `i I a A` enter insert mode (Esc leaves it). Enter jumps to the prompt, Esc comes back. Ctrl+S saves (a user save may contain a syntax error, with a warning). F2 strict/highlight, F5 edit mode, F3 audit, F6 stops the model (also the Stop button).

## Proposals and tweaks
Approving applies the text to the buffer, saves it and commits to `codeling/scratch`. Tweak opens a sub-view: the same editor, limited to the proposed lines, where you can edit by hand or highlight lines and prompt the model; that gives a new proposal you can approve (into the sub-view), deny or tweak again, as deep as you like. "Use this" hands the result up one level. If the model fails twice in a row and its last attempt had a syntax error, that attempt is handed to you as MALFORMED: Approve is disabled until it compiles.

In the proposal popup: Enter approves, Space tweaks, Esc denies; the body scrolls (wheel, arrows, PageUp/PageDown) and the buttons stay pinned below it. Enter on a malformed proposal does nothing but warn.

Settings: F7 or Ctrl+, (many terminals do not report Ctrl+, so F7 is the reliable one) opens a menu; for now it has one switch, model thinking (off by default). It is saved to `settings.json` in this folder. With thinking on, the reasoning streams into the "model is working" dropdown in dim italics, and a tool call the model wrote inside its reasoning is picked up instead of being lost.

Thinking (for models that have a thinking mode, like SmolLM3): a budget slider in settings (F7): 0 (off, the default, since Qwen has no thinking mode), 256, 512, 1024, 2048 or 4096 tokens, saved in `settings.json`. The chat template (`codeling/smollm3-tools.jinja`) always opens the model's `<think>` block, so thinking cannot be skipped, even right after a tool result. The model gets that many tokens of thinking; past that the stream is cut and the model is handed its own notes and told to call the tool, so a rambling 3B model still acts. An edit that repeats an import already in the file is rejected with a clear reason.
`scripts/sqlite_migrate.py WORKDIR [MODEL_URL]` is the end-to-end check: it migrates the demo from JSON to SQLite one locked region at a time (needs a running model server).

Force output: while the model is working, the "Force output" button (or F8) cuts its thinking short; it is handed its notes and told to call the tool now. Use it when you can see in the dropdown that the thinking is already right.

Context: besides the locked lines, the model is shown a read-only block built from the editor's buffer: the top of the file (imports and constants, up to 12 lines) and a one-line outline of the other definitions (up to 20). It deliberately does not see the lines right next to the lock, because the model copies those into its edit.

Indentation: the model is bad at it, so a replacement is shifted as a whole until its first line matches the indentation of the first non-blank line it replaces (the proposal says `[re-indented +4]`). If the shifted text is not valid Python but the text as written is, the text as written is used. Spaces only; other file types are left alone.

Files: the `+` above the file list creates a new `.py` file (a name without an extension gets `.py`; folders in the path are made) and opens it; the pencil renames the highlighted file (or the open one). Both are also in the command palette (Ctrl+P: "New file", "Rename file"). In a git repo each is committed on `codeling/scratch`, like a save. Needs a daemon restart.

Ask: the fourth edit mode (the button just says ASK). Highlight code, type a question, and the model answers in the log. It gets no tools and nothing is proposed or changed.

Shell commands: type `!command` in the prompt (for example `!pytest -q`) to run it in the project folder; the output tail and exit code go in the log, and the model sees them on your next prompt, so you can then ask why a test failed. 2 minutes at most per command. The daemon now refuses websocket connections that come from a web page (an `Origin` header), since it can run commands.

Batch mode (F4): the same run as Plan mode, with you in place of the planner. F4 turns it on (save the buffer first); highlight lines as usual and press Enter: a small dialog asks what they mean, R replace (then type the task), I insert new code after them (then the task), D delete. Queued edits are listed in the log and counted in the status line; selections that overlap are refused, and you can switch files between selections. F4 again with a queue opens Run / Discard / Keep queueing. The "Run with" dropdown picks the executor. The queue runs each file's edits from the bottom up, so one edit never moves the lines of another still waiting; every step is the usual diff popup (Deny skips, Stop ends the run), and a step whose first line no longer reads as it did when queued is skipped. Needs no planner call.

Plan (agentic mode): the last edit mode. Describe the feature (highlight where you are, but the plan can reach any file). The planner (the model picked in settings, F7) greps the codebase and writes a markdown plan. The daemon saves it as `.codeling/plans/plan-N.md` in the project (`.codeling/` gets its own `.gitignore`, so plans are never committed), and it is shown rendered in the proposal popup. Tweak opens the plan in the editor: edit it by hand, or highlight lines and prompt the model. Approve writes the plan back to its file and starts the second pass: the same planner turns the plan into steps, `{file, edit, symbol or line, task}` with `edit` one of replace, insert, delete, create. The daemon checks every step (known edit, editable file that exists or is made by an earlier create step, the anchor really found, and a step for every function the plan's Where section names) and gives the planner one retry with the problems. Then the executor chosen in the "Run with" dropdown (local model, Claude Haiku, Sonnet or Opus; saved in `settings.json`) goes through the steps one at a time, doing what you would do by hand: open the file (a create step makes it first), highlight the anchor's lines (replace and delete: the whole function or the exact line; insert: blank lines opened after the anchor, or at the end of the file), set the edit mode, and send the step's task in strict mode. Each step ends in the usual diff popup, headed "Step 2/5". Approve saves and commits it and goes on; Deny skips to the next step (lines opened for an insert go away again); the purple Stop button (or S) ends the run and the log lists the steps not done. Anchors are names or exact lines, never line numbers, and are found again when their step runs, so they survive the edits before them; a step whose anchor is gone is skipped with the reason. Plan mode wants a saved buffer (Ctrl+S) because the steps open and save files. Choosing Plan mode or the local executor starts the local model server if none is running (the last local model you picked, else the default). Not built yet: tests as the gate for each step, replanning after a skip, auto-approve.

Failed attempts: the second settings slider (F7), 1 to 5, is how many failed attempts in a row the model gets before its broken proposal is handed to you to fix by hand (default 2; 1 means the very first bad proposal). Only attempts that produced code with a syntax error can be handed over.

Empty files: an edit into an empty file (or a locked range of blank lines) works in every mode; in insert mode the model needs no anchor line there.

## Indexer (DESIGN.md M1) and the Crypt experiment

`codeling/index.py` indexes a project (Python `ast`; in-memory SQLite: `files`, `symbols`, `edges`, rebuilt incrementally by content hash). `python -m codeling.index ROOT [--outline PATH | --search QUERY | --context PATH START END --prompt WORDS]`.
The daemon uses it for every prompt: a read-only block with this file's header and outline (from the editor buffer), what the selected lines use, the APIs of the modules the file imports (class fields and constant values included), callers of the enclosing function, matches for the request words and a project map, about 6,000 characters, never the selected lines. A prompt's `context` field picks `"index"` (default), `"file"` (the older same-file block) or `"none"`.

Experiment (scripts/rpg_trials.py): SmolLM3-3B (thinking budget 512, strict lock, 2 attempts) rewrites one stubbed function at a time of a small Textual dungeon crawler ("Crypt", scripts/rpg/reference, hand-written by Claude), and hidden tests (scripts/rpg/tests) judge it. Requests describe behaviour only and never name another module's fields, so only context can supply them. 12 functions x 2 repetitions per arm:

| context | passed |
|---|---|
| none | 0/24 |
| file (same-file header + outline) | 0/24 |
| index | 6/24 (damage 2/2; strike, move, spawn_monster, action_fight 1/2) |

Without the index the model invents names (`attack_power`, `calculate_damage`, `player.x`); with it, it uses the real fields. It does not fix wrong logic (level-up loops, save/load, UI), and one pass (`action_fight`) double-applies damage, which the tests do not catch. Indicative, not statistics. `scripts/rpg_build.py` (run it with `scripts/run_rpg_build.sh OUTDIR`: own model server, low priority, stops everything when done; `RESUME=1` retries only the failed steps) has SmolLM3 write the whole game from an empty project, one definition per step, with me as architect giving each step's request. Steps saved of 35, after each round of fixes to the edit checks and to how the steps are split: 17, 24, 28, 30, then 33 and 34 after resuming only the failed steps. It never reached a game that imports. What changed along the way: a malformed step becomes one step per constant or class (a whole module or three classes in one request failed every time; imports as their own step); imports that cannot resolve and names used at import time but never defined are rejected with the reason (`bad_import`, `undefined_name`); an edit that drops a function's `def` line, or comments it out, is rejected (`lost_definition`). The best build (`crypt_scratch_5_resumed3`, 34/35) still fails: the model copies the harness's `# TODO` placeholder into its answer and writes `# use_item(...)` where the `def` belongs, so the function body ends up inside the function above, and the UI class step fails. Later: after adding an undefined-name-in-functions lint and a call-arity check (`bad_call`: calls to project functions/classes must bind against the indexed signature), the best build (`crypt_scratch_5_resumed15`, 35/35 steps saved, audit clean) passes 6 of 20 hidden tests. Checks added along the way: undefined names inside functions (with the exact `from x import y` line to add, from the index), calls that cannot bind to the indexed signature, `from module import Name` where the module has no `Name`, and attribute reads on parameters annotated with a project class that has no such member. `FEEDBACK=1` passes (the failing test's one-line error quoted back into the request for the function it points at, found from the traceback line) took the best build to 8/20 (`crypt_scratch_5_resumed17`: fight_round tests pass after `is_dead` was fixed from its traceback line); the next pass came back at 6/20, because each redo can break what a previous one fixed. The score bounces between 6 and 8, so more passes are a lottery, not progress. `scripts/rpg_climb.py` (keep the best build, redo what the failing tracebacks point at, keep a pass only if the score rises) tried two more passes from the 8/20 build and got 6/20 and 7/20, so it stopped with 8/20 as the best. What is left needs types the checks do not have: `self.world` in the UI class, attributes of untyped locals, and wrong logic in `gain_xp`, `fight_round`, `use_item`, `save_state`/`load_state` and the UI handlers. Earlier state (`crypt_scratch_5_resumed6`): the app imports and starts, but the hidden tests gave 1 passed / 19 failed. Failures are mostly names missing inside function bodies (`MONSTERS`, `make_player`, `SAVE_VERSION` used but never imported; the import-time check cannot see function bodies, so a full undefined-name lint is the obvious next check), a shadowed local (`damage = damage(...)`), literal placeholder text from the request ('<monster name> dies'), a missing `gain_xp`, and a trailing period on log lines. Conclusion: with the index and tiny steps, SmolLM3-3B writes most single functions with the right names, but it does not reliably produce a whole working Textual app, and the first-draft work is better done by the bigger model (the Qwen-first workflow).


## Code blocks instead of tool calls (branch `codeblock-edits`)

`format: "block"` (the TUI default on this branch; `"tool"` in `settings.json` switches back): the model gets no tools and replies with one ```python block that rewrites the locked lines; Codeling makes the `edit_range` call itself, so every check still applies. Delete mode still uses its tool.

First-draft experiment (`scripts/pygame_compare.py`, SmolLM3-3B, "a simple top-down 2D racing game in Pygame", same thinking budget and output cap, 3 runs per arm, results in `~/scratch/codeling_examples/pygame_race/`):

| Arm | Wrote a real file | Ran without crashing | Responded to keys |
|---|---|---|---|
| Tool call in Codeling | 0 of 3 | 0 | 0 |
| Plain chat | 3 of 3 | 1 | 1 |
| Code block in Codeling | 3 of 3 | 3 | 2 |

On an empty file the tool call made the model write tiny anchored inserts (`insert_after` a line that is not there) instead of the file. None of the games is a good racing game; the block format fixes getting a runnable file, not quality. Three runs per arm: strong hint, not proof.
