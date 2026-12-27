"""Agent loop. Talks to the model (OpenAI-compatible llama-server) and to the MCP tool server.
The lock/base_hash/mode are injected here, in code; the model never sees or controls them."""
import asyncio
import json
import re

import httpx

from codeling.locks import text_hash

HIDDEN = {"base_hash", "mode", "lock_start", "lock_end", "text"}
STRICT_HIDDEN = HIDDEN | {"path", "start", "end"}  # in strict mode the lock decides these, not the model
SYSTEMS = {
    "replace": "You edit Python code by calling edit_range exactly once. new_text must contain ALL the locked lines again, "
               "with your change applied and every unchanged line kept exactly. The block is re-indented to fit, so only keep indentation consistent relative to its first line. Only the locked lines can change: do not add imports or other lines "
               "that belong outside them, and use the names listed in the context (imports, constants, other functions) instead of inventing new ones. Do not write code in prose.",
    "insert": "You add code by calling insert_after exactly once, with an inserts list: one {after_text, new_text} item per place. "
              "after_text is ONE existing line copied exactly; new_text is just the new line(s), indentation is handled for you. "
              "To add something at the start of a function, use its def line as after_text. To add inside a try or except block, use the try: or except line. "
              "If the locked lines are empty, just give new_text (after_text can be left empty). Do not retype existing code. Do not write code in prose.",
    "delete": "You delete code by calling delete_lines exactly once with first_text (one existing line copied exactly) and, for several lines, last_text. "
              "Do not write code in prose.",
}
BLOCK_SYSTEM = ("You edit Python code. Reply with the complete new version of the locked lines in ONE ```python code block, and nothing after it. "
                "It must contain ALL the locked lines again, with your change applied and every unchanged line kept exactly (if the locked lines are empty, just write the new code). "
                "The block is re-indented to fit, so only keep indentation consistent relative to its first line. Only the locked lines can change: do not add imports "
                "that belong outside them, and use the names listed in the context (imports, constants, other functions) instead of inventing new ones.")
TEXT_BLOCK_SYSTEM = ("You edit a text file. Reply with the complete new version of the locked lines inside ONE fence of FOUR backticks (```` on its own line before and after), and nothing after it. "
                     "Four, because the text may itself contain ``` code blocks: those stay inside your fence. "
                     "It must contain ALL the locked lines again, with your change applied and every unchanged line kept exactly (if the locked lines are empty, just write the new text). "
                     "Only the locked lines can change.")


FENCE_LINE = re.compile(r"^[ \t]*(`{3,})[\w+-]*[ \t]*$")


def fenced_text(content):
    """The text of a reply for a non-Python file. The text may hold ``` blocks of its own, so the fence that counts is the outer one:
    if the reply is wrapped in a fence (first non-blank line opens it, last non-blank line is a bare fence at least as long), that is it, inner blocks included;
    failing that, a fence of four or more backticks anywhere (after some chatter), up to the last bare fence as long as it. Anything else is None, never
    an inner block: a README with a code example must not be replaced by the example."""
    lines = (content or "").split("\n")
    fences = [(i, len(m.group(1))) for i, l in enumerate(lines) if (m := FENCE_LINE.match(l))]
    bare = lambda i: not lines[i].strip("` \t")
    live = [i for i, l in enumerate(lines) if l.strip()]
    first = next(((i, n) for i, n in fences if live and i == live[0]), None) or next(((i, n) for i, n in fences if n >= 4), None)
    if not first:
        return None
    a, n = first
    closes = [i for i, k in fences if i > a and k >= n and bare(i) and (a != live[0] or i == live[-1])]
    if not closes:
        return None
    body = "\n".join(lines[a + 1 : closes[-1]])
    return body.rstrip("\n") + "\n" if body.strip() else None


def extract(content, path):
    return fenced_code(content) if str(path).endswith(".py") else fenced_text(content)


def fence_for(text):  # a fence for showing text to the model that no line of the text can close
    return "`" * max(3, max((len(r) for r in re.findall(r"`+", text)), default=0) + 1)


def block_system(path):
    return BLOCK_SYSTEM if str(path).endswith(".py") else TEXT_BLOCK_SYSTEM


THINK_NOTE = (" First think briefly: a few sentences on what the new code must do, and no more than that. "
              "Never write out the full code while thinking; when you know what to do, call the tool.")
LINES_FROM_ONE = " Line numbers start at 1: the first line of a file is line 1, not 0."
EDIT_TOOLS = {"edit_range", "insert_after", "insert_at_top", "delete_lines"}


DEFAULT_THINK = 1024  # token budget used when a client just says think=true


class Model:
    def __init__(self, url="http://localhost:8080", stop=("</tool_call>",)):
        self.url, self.stop = url, list(stop)
        self.max_tokens = None  # experiments set a fixed cap; None keeps the default (thinking budget + 1500)

    async def wait_ready(self, give_up=120):
        """llama-server answers 503 on /health while it loads the model: wait for it (every 2 s, up to give_up s) instead of failing the request.
        Any other answer, or none at all, goes on: the request itself then reports what is wrong."""
        async with httpx.AsyncClient(timeout=5) as c:
            for _ in range(give_up // 2):
                try:
                    if (await c.get(f"{self.url}/health")).status_code != 503:
                        return
                except httpx.HTTPError:
                    return
                await asyncio.sleep(2)

    async def chat(self, messages, tools, think=False, on_delta=None) -> dict:
        """Streams the reply. on_delta(kind, text) sees every fragment as it arrives: kind is thinking | content | tool."""
        budget = DEFAULT_THINK if think is True else int(think or 0)  # `think` is a token budget for the reasoning; 0 = off
        limit = budget * 4  # chars of reasoning we allow, at about 4 chars per token
        body = {"messages": messages, "temperature": 0.2, "max_tokens": self.max_tokens or (budget + 1500 if budget else 1024), "stop": self.stop,
                "chat_template_kwargs": {"enable_thinking": bool(budget)}, "stream": True} | ({"tools": tools} if tools else {})
        content, reasoning, calls, finish = "", "", {}, None
        await self.wait_ready()
        async with httpx.AsyncClient(timeout=600) as c, c.stream("POST", f"{self.url}/v1/chat/completions", json=body) as r:
            r.raise_for_status()
            async for line in r.aiter_lines():
                if not line.startswith("data: ") or line.strip() == "data: [DONE]":
                    continue
                ch = json.loads(line[6:])["choices"][0]
                d = ch.get("delta") or {}
                for kind, key in (("content", "content"), ("thinking", "reasoning_content")):
                    if d.get(key):
                        content, reasoning = (content + d[key], reasoning) if kind == "content" else (content, reasoning + d[key])
                        if on_delta and await on_delta(kind, d[key]) and kind == "thinking" and not content and not calls:  # True = the user wants output now
                            finish = "thinking_limit"
                for tc in d.get("tool_calls") or []:
                    slot = calls.setdefault(tc.get("index", 0), {"id": "", "type": "function", "function": {"name": "", "arguments": ""}})
                    slot["id"] = tc.get("id") or slot["id"]
                    f = tc.get("function") or {}
                    if f.get("name"):
                        slot["function"]["name"] += f["name"]
                        on_delta and await on_delta("tool", f["name"] + " ")
                    if f.get("arguments"):
                        slot["function"]["arguments"] += f["arguments"]
                        on_delta and await on_delta("tool", f["arguments"])
                finish = ch.get("finish_reason") or finish
                if finish == "thinking_limit" or (len(reasoning) > limit and not content and not calls):  # forced, or rambling: stop the stream (this also stops the server)
                    finish = "thinking_limit"
                    break
        msg = {"role": "assistant", "content": content, "_finish": finish}
        if reasoning:
            msg["reasoning_content"] = reasoning
        if calls:
            msg["tool_calls"] = [calls[k] for k in sorted(calls)]
        return msg


def parse_text_call(content):
    """Fallback: small models sometimes print the tool call as text instead of a structured call."""
    c = (content or "").replace("<tool_call>", "").replace("</tool_call>", "").strip()
    i = c.find("{")
    try:
        d, _ = json.JSONDecoder().raw_decode(c[i:]) if i >= 0 else (None, 0)
    except ValueError:
        return None
    if isinstance(d, dict) and "name" in d and isinstance(d.get("arguments", {}), (dict, str)):
        return {"id": "text", "function": {"name": d["name"], "arguments": d.get("arguments", {})}}


def to_openai(mcp_tools, hidden=HIDDEN, only=None):
    out = []
    for t in mcp_tools:
        if only and t.name not in only:
            continue
        schema = json.loads(json.dumps(t.input_schema if hasattr(t, "input_schema") else t.inputSchema))
        schema["properties"] = {k: v for k, v in schema.get("properties", {}).items() if k not in hidden}
        schema["required"] = [k for k in schema.get("required", []) if k not in hidden]
        desc = t.description or ""
        if t.name == "insert_at_top":
            desc = "ONLY for one addition at the very start of the function body, right after the def line. Cannot insert anywhere else. If the task mentions several places (for example try and except blocks), use insert_after instead."
        if t.name == "insert_after":
            desc = "Insert new lines. inserts is a list with one item per place: {\"after_text\": an existing line copied exactly, \"new_text\": just the new line(s)}. Put several items in one call to insert in several places."
        if t.name == "edit_range" and "start" in hidden:  # strict: the lock picks the lines, so say what new_text must be
            desc = "Replace the locked lines. new_text must contain ALL locked lines again, including the def line and every unchanged line, with your change applied."
        out.append({"type": "function", "function": {"name": t.name, "description": desc, "parameters": schema}})
    return out


FENCE = re.compile(r"```[\w+-]*[ \t]*\n(.*?)```", re.S)


def fenced_code(content):
    """The first fenced code block in a reply, or None. A block that is a pretend tool call ({"name": ..., "arguments": {"new_text": ...}},
    often with Python-style triple quotes that make it invalid JSON) gives just its new_text, or nothing: it must never be taken as code."""
    m = FENCE.search(content or "")
    body = m.group(1) if m else ""
    if re.match(r'\s*\{\s*"name"\s*:', body):
        t = re.search(r'"new_text"\s*:\s*"""\n?(.*?)"""', body, re.S)
        body = t.group(1) if t else ""
    return body.rstrip("\n") + "\n" if body.strip() else None


DEF = re.compile(r"\s*(async\s+def|def|class)\s")


def context(buffer, lock, header=12, outline=20):
    """Read-only context for the model, from the editor's buffer (saved or not): the top of the file (imports, constants) and a one-line
    outline of the other definitions. Not the lines right next to the lock: the model copies those into its edit. Empty when there is nothing to show."""
    lines, s, e = buffer.splitlines(), lock.start, lock.end
    outside = [i for i in range(1, len(lines) + 1) if not s <= i <= e]
    first_def = next((i for i in range(1, len(lines) + 1) if DEF.match(lines[i - 1]) or lines[i - 1].startswith("@")), len(lines) + 1)
    top = [i for i in outside if i < first_def and lines[i - 1].strip()][:header]
    defs = [i for i in outside if DEF.match(lines[i - 1])][:outline]
    show = lambda rows: "\n".join(f"{i}: {lines[i - 1]}" for i in rows)
    parts = [("Top of the file", top), ("Other definitions", defs)]
    body = "\n\n".join(f"{title}:\n{show(rows)}" for title, rows in parts if rows)
    return f"Context from the rest of the file, read-only (you cannot change these lines; do not repeat them in an edit):\n{body}\n\n" if body else ""


async def run_agent(model, session, tools, prompt, lock, path, buffer, emit, max_steps=6, think=False, edit="replace", fail_limit=2, force=None, ctx=None, fmt="tool", memo="", verify=None, verify_limit=3):
    """Returns a proposal dict, or None. `verify(proposal)` (async) gives the failure text of the tests run on the edit, or None when they pass; a failure goes back to the model, up to `verify_limit` times, and then the proposal is returned with the failure in its summary. `buffer` is the editor's text (what the user sees, saved or not); `lock` is a locks.Lock.
    After `fail_limit` failed attempts in a row, if the last syntax-error draft exists it is returned with `malformed` set,
    so the user can fix it by hand instead of getting nothing. `force` is an asyncio.Event: when set, the model's thinking is cut short."""
    base_hash, strict = text_hash(buffer), lock.mode == "strict"
    block = fmt == "block" and edit in ("replace", "insert")  # the model writes a code block and no tool call; the edit is made here, over the locked lines
    shown = [] if block else tools
    code = "\n".join(await _lines(session, path, lock, buffer))
    fence = fence_for(code) if not str(path).endswith(".py") else "```"
    note = THINK_NOTE.replace("call the tool", "write the code block") if block else THINK_NOTE
    messages = [
        {"role": "system", "content": ("" if think else "/no_think ") + (block_system(path) if block else SYSTEMS[edit]) + LINES_FROM_ONE + (note if think else "")},
        {"role": "user", "content": f"File {path}, locked lines {lock.start}-{lock.end}:\n{fence}\n{code}\n{fence}\n{context(buffer, lock) if ctx is None else ctx}{memo}Task: {prompt}"},
    ]
    fails, draft, vfails = 0, None, 0

    async def handoff():  # True when the model has failed enough in a row and we hold a malformed draft to give the user
        if fails >= fail_limit and draft:
            await emit(f"The model failed {fails} times in a row. Handing you its last attempt (malformed: {draft['malformed']}); fix it with Tweak.")
            return True

    for step in range(max_steps):
        async def on_delta(sub, text):
            await emit(text, "stream", sub=sub)
            return sub == "thinking" and force is not None and force.is_set()

        await emit(f"\n-- model call {step + 1} --\n", "stream", sub="step")
        force and force.clear()
        msg = await model.chat(messages, shown, think=think, on_delta=on_delta)
        force and force.clear()
        if think:
            r = msg.get("reasoning_content")
            await emit(f"(thought for {len(r)} chars)" if r else "(the model skipped thinking)")
        calls = msg.get("tool_calls") or []
        if not calls and think and (msg.get("_finish") == "thinking_limit" or (msg.get("_finish") == "length" and msg.get("reasoning_content"))):
            await emit(f"(thinking cut short; handing the model its notes and asking for the {'code block' if block else 'tool call'})")  # thinking helped; now make it act
            notes = (msg.get("reasoning_content") or "(none)")[-4000:]
            msg = await model.chat(messages + [{"role": "user", "content": f"Your notes so far:\n{notes}\n\nThat is enough thinking. " + ("Write the code block now." if block else "Call the tool now.")}],
                                   shown, think=False, on_delta=on_delta)
            calls = msg.get("tool_calls") or []
        if block:  # the code block is the edit: Codeling makes the edit_range call itself
            if code := extract(msg.get("content"), path):
                calls = [{"id": "0", "function": {"name": "edit_range", "arguments": {"new_text": code}}}]
            else:
                fails += 1
                await emit(f"no code block in the reply (finish_reason={msg.get('_finish')}, content={(msg.get('content') or '')[:300]!r})")
                messages += [{"role": "assistant", "content": msg.get("content") or ""}, {"role": "user", "content": "There was no code block. Reply with the new " + ("code in one ```python block." if path.endswith(".py") else "text inside one fence of four backticks (````), nothing outside it.")}]
                continue
        if not calls and (c := parse_text_call(msg.get("content"))):
            calls = [c]
        if not calls and think and (c := parse_text_call(msg.get("reasoning_content"))):  # thinking mode often writes the call inside its reasoning
            await emit("(the model wrote its tool call inside its thinking; using it)")
            calls = [c]
        if not calls and edit == "replace" and (code := extract(msg.get("content"), path)):  # a model that answers with a code block instead of calling the tool
            await emit("(the model wrote its replacement as a code block instead of calling the tool; using it)")  # the lock and the syntax check still apply
            calls = [{"id": "0", "function": {"name": "edit_range", "arguments": {"new_text": code}}}]
        if not calls:
            await emit(f"model made no tool call (finish_reason={msg.get('_finish')}, content={(msg.get('content') or '')[:300]!r}, keys={sorted(k for k in msg if msg[k])})")
            return None
        call = calls[0]
        name, args = call["function"]["name"], call["function"]["arguments"]
        offered = {t["function"]["name"] for t in tools}
        if name not in offered:  # the edit mode is enforced here, in code, whatever the model tries to call
            fails += 1
            await emit(f"BLOCKED: model called {name}, but this edit mode only allows {sorted(offered)}")
            messages += [{"role": "assistant", "content": ""}, {"role": "user", "content": f"The tool {name} is not available. Use one of: {', '.join(sorted(offered))}."}]
            if await handoff():
                return draft
            continue
        try:
            args = json.loads(args, strict=False) if isinstance(args, str) else dict(args)  # strict=False: raw newlines inside strings are fine
        except ValueError as e:  # the model emitted broken JSON; show it and let the model retry instead of crashing
            fails += 1
            await emit(f"bad tool arguments ({e}); raw: {args!r}"[:500])
            messages += [{"role": "assistant", "content": ""}, {"role": "user", "content": "That tool call was not valid JSON. Call the tool again with valid JSON arguments."}]
            if await handoff():
                return draft
            continue
        messages.append({"role": "assistant", "content": msg.get("content") or ""} if block else {"role": "assistant", "content": msg.get("content") or "", "tool_calls": [  # always the OpenAI shape: arguments is a JSON string
            {"id": call.get("id") or "0", "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}]})
        if name in EDIT_TOOLS:
            if strict or block:  # the lock picks the file (and, for edit_range, the lines); a code block carries no line numbers
                args["path"] = path
                if name == "edit_range":
                    args.update(start=lock.start, end=lock.end)
            args.update(base_hash=base_hash, mode=lock.mode, lock_start=lock.start, lock_end=lock.end, text=buffer)
        await emit(f"tool {name}({', '.join(f'{k}={str(v)[:60]!r}' for k, v in args.items() if k not in HIDDEN)})")
        res = await session.call_tool(name, args)
        raw = res.content[0].text
        data = json.loads(raw) if raw.startswith("{") else {}
        if "proposal" in data:
            bad = verify and await verify(data["proposal"])
            if not bad:
                return data["proposal"]
            vfails += 1
            await emit(f"the tests fail on that edit (try {vfails}/{verify_limit}):\n{bad}")
            if vfails >= verify_limit:
                return data["proposal"] | {"summary": f"{data['proposal'].get('summary', '')} NOT VERIFIED, the tests still fail: {bad[-300:]}".strip()}
            raw = f"The tests fail with your edit:\n{bad}\nRead the failure, work out what the code must do, then " + ("reply with the corrected code block." if block else "call the tool again.")
            messages.append({"role": "user", "content": raw})
            continue
        if "rejected" in data:
            fails += 1
            draft = data.get("draft") or draft
            await emit(f"REJECTED {data['rejected']}: {data.get('detail', '')}")
            raw = f"That edit was rejected: {data['rejected']}: {data.get('detail', '')}. Think about what went wrong, then " + ("reply with the corrected code block." if block else "call the tool again.")  # the draft stays out of the context
        else:
            raw = f"Tool result: {raw[:2000]}"
        messages.append({"role": "user", "content": raw})  # a user turn, not a tool message, so the template keeps thinking on
        if await handoff():
            return draft
    await emit("gave up after max steps")
    return None


ASK_SYSTEM = ("You answer questions about code. Be brief and concrete, and point to line numbers when useful. "
              "Do not rewrite the code unless asked." + LINES_FROM_ONE)


GREP_NOTE = (" You cannot see the project, only the lines you are given. Your FIRST reply must be a call to the grep tool (a short regex for an identifier from the question, like a function or constant name, not a plain English word); never answer before you have a grep result. "
             "The pattern is a regex, so try several guesses at once with |, like name_a|name_b, and write names as they appear in code (snake_case). Plain words work; do not add backslashes. Only to list what a file defines, grep for '^def |^class |^@|    @' (definitions and decorators); a decorator hit shows [decorates name]: those names are the ones it registers or exposes; defs without a decorator are helpers; in every other search do not use ^ or =, just the words. To find where a limit or setting is used, guess several related words with |. search_symbols finds functions and classes by part of their name. "
             "Results are path:line: text  [in function], which names the function a hit is inside. Use read_range on a hit if you need the lines around it. Then answer in two or three sentences, citing path:line, using only what the tool returned. If grep finds nothing after two tries, say it was not found.")
GREP_AFTER = "\n\nAnswer from these results only. If they do not contain the answer, call grep again with a different pattern."
GREP_NONE = " found no matches. Call grep again with one identifier, or several guesses at once with |."


PLAN_SYSTEM = ("You plan a code change; another, smaller model will carry it out one place at a time. That model cannot see the project, cannot guess, and does exactly what a step says and nothing else, so each step must be complete on its own. "
               "You cannot see the project either, only the lines you are given. Your FIRST reply must be a call to the grep tool (a regex for identifiers from the request, several guesses at once with |, names as they appear in code); "
               "then use read_range on every function you will change, and on the tests if the request names any. "
               "When you know enough, reply with the plan in markdown and nothing else, with these sections. "
               "## Goal: one or two sentences. "
               "## Where: one line per file, `path`: then every function, class or module constant that changes or is added, each in backticks and spelled exactly as in the code. "
               "## Steps: numbered, ONE function, class or constant per step (a new helper is its own step, and comes before the steps that call it). Each step puts the name in backticks and says exactly what it must do: what it takes, what it returns, "
               "the exact SQL, formulas, messages and keys, and what it keeps from the old code (the signature, the return type). Use the real names and values you read. "
               "Never write only 'implement X using Y' or 'fix X': the small model cannot work out the rest. Short snippets (a SQL statement, a formula) are good; never a whole function. "
               "## Check: each test or command with its exact expected result. "
               "Example, from another project. Bad step: 'Implement `load_items` using SQLite.' Good step: '`load_items()` (keep the signature): open `sqlite3.connect(DB)`, run `CREATE TABLE IF NOT EXISTS items (name TEXT PRIMARY KEY, qty INTEGER)`, "
               "then `SELECT name, qty FROM items` and return a list of dicts with keys name and qty, one per row, or [] when there are none. Close the connection before returning.'" + LINES_FROM_ONE)


LOCATE_SYSTEM = ("You turn a plan into steps for a smaller model that makes ONE edit per step, in order. You cannot see the project. "
                 "Your FIRST reply must be a call to the grep tool (a regex for identifiers from the plan, several guesses at once with |, names as they appear in code); use read_range on a hit for the lines around it. "
                 "Then reply with ONLY a ```json block: a list of steps, each {\"file\": path, \"edit\": \"replace\" | \"insert\" | \"delete\" | \"create\", \"symbol\": a function or class name (Class.method for a method) or a module-level constant such as DB, "
                 "or \"line\": one existing line copied exactly, \"task\": what to do, \"tests\": optional, the names of the tests that must pass after this step (a shared prefix like test_gain_xp is fine)}. "
                 "replace and delete need a symbol or a line: the whole function or class (or that one line) is what the edit may change. To change code inside a function, replace the whole function; to add a method, replace the method it should follow and ask for both. "
                 "insert adds a NEW top-level definition after the symbol (or at the end of the file when there is no symbol or line). create makes a new empty file (give it an extension) and writes its task into it; later steps may then use that file. "
                 "If tests are named, read them (grep, then read_range) and write the exact rule they check into each task as numbered steps of pseudo-code (the formulas, the order of updates, the exact wording of messages), because the smaller model cannot work it out from the tests. Write one step for EVERY function or class the plan says to change; none may be left out. Copy each step's full text from the plan into its task, with every name, value and SQL statement; never shorten it to a summary. Every task must stand alone: use the real names you found, say exactly what the code must do (the rules and values from the plan), and change one place only. Fewer, larger steps are better than many tiny ones." + LINES_FROM_ONE)


SPEC_SYSTEM = ("You help a much smaller model write one function. The current body is wrong and is not shown. From the signature, the tests and the task, work out by hand what the tests require: "
               "go through each assertion with its numbers, and find the formula or loop that gives exactly those results. Then reply with ONLY that algorithm as numbered plain-English steps "
               "(formulas, loops, the order of updates, the exact return values and message texts the tests check). No Python code, no commentary.")


ADVISE_SYSTEM = ("A much smaller model wrote a function and its tests fail. Read the failing assertions and work through their numbers by hand. "
                 "Reply with ONLY two to five numbered plain-English steps: what its code gets wrong, and exactly what the code must do instead (formulas, loops, order of updates). No Python code, no commentary.")


def suggested_grep(content):
    """The pattern of a grep the model wrote about instead of calling: `grep -r "x"`, `pattern `x``. None when there is none."""
    m = re.search(r"\bgrep\b[^\n`'\"]{0,40}[`'\"]([^`'\"\n]{1,80})[`'\"]", content or "")
    return m and m.group(1)


def grep_feedback(pattern, raw):
    """What the model sees after a grep: the hits, or a plain "no matches", never the raw JSON (small models copy it into the answer)."""
    try:
        got = json.loads(raw)
        text = got["text"]
    except (ValueError, KeyError, TypeError):
        return f"Tool result: {raw[:2000]}"
    cut = "\n(MORE RESULTS WERE CUT OFF: this list is incomplete. Search a narrower pattern or a single file to see the rest.)" if got.get("next_cursor") else ""
    return f"grep {pattern!r}" + (f" found:\n{text}{cut}{GREP_AFTER}" if text.strip() else GREP_NONE)


def plain_pattern(pattern):
    """Small models anchor guesses (a name with a leading caret, a trailing dollar or an equals sign) so they match nothing; anchors only matter when listing definitions."""
    p = str(pattern or "").replace("\\|", "|")  # `a\|b` is grep's alternation; in ripgrep it would mean a literal pipe
    return p if re.search(r"def|class|@", p) else re.sub(r"\s*=+\s*$", "", p.strip().lstrip("^").rstrip("$")) or p


def unverified(answer, seen):
    """The path:line references in an answer that no tool result contained: small models invent them."""
    return sorted(set(re.findall(r"[\w./-]+\.\w+:\d+", answer)) - seen)


def pattern_parts(pattern):
    """`zebra_count` -> `zebra|count`: the words of a snake_case guess, for when the whole guess matches nothing. None when there is nothing to split."""
    parts = [w for w in re.split(r"[^A-Za-z0-9]+", pattern) if len(w) >= 3]
    return "|".join(parts) if len(parts) > 1 and "|" not in pattern else None


def strip_echo(answer):
    # shortcut: only strips our own feedback headers at the very start; if models echo elsewhere, filter by message history instead
    answer = re.sub(r"\A(Tool result:|grep '[^\n]*' found)[\s\S]*?(\n\s*\n|(?=Answer:))", "", answer.strip())
    return re.sub(r"\AAnswer:\s*", "", answer).strip()


async def ask(model, session, prompt, lock, path, buffer, emit, think=False, force=None, ctx=None, memo="", tools=None, scope="file", max_steps=4, write=""):
    """Ask mode: answer a question about the selected lines. Nothing is proposed. Returns the answer text.
    With `tools` (grep, read_range) the model may search first; scope "file" pins every call to this file.
    write: a system prompt for a long written answer (a plan, a step list): it replaces the Q&A instructions, and search steps are not cut at 300 tokens, where the answer may already come."""
    code = "\n".join(await _lines(session, path, lock, buffer))
    fence = fence_for(code) if not str(path).endswith(".py") else "```"
    ctx = "" if tools else ctx  # a model that can search should not be handed an index to answer from memory
    messages = [{"role": "system", "content": ("" if think else "/no_think ") + (write or ASK_SYSTEM + (GREP_NOTE if tools else "")) + (" First think briefly, then answer." if think else "")},
                {"role": "user", "content": f"File {path}, selected lines {lock.start}-{lock.end}:\n{fence}\n{code}\n{fence}\n{context(buffer, lock) if ctx is None else ctx}{memo}{'Request' if write else 'Question'}: {prompt}" + ("\nCall grep now." if tools else "")}]

    async def on_delta(sub, text):
        await emit(text, "stream", sub=sub)
        return sub == "thinking" and force is not None and force.is_set()

    offered, grepped, seen = {t["function"]["name"] for t in tools or []}, set(), set()  # seen: path:line the tools showed
    for step in range(max_steps if tools else 1):
        force and force.clear()
        last = step == max_steps - 1
        if tools and last:  # no tools on the last call: say so, or the model repeats "call grep again"
            messages.append({"role": "user", "content": "No more searching. Write your answer now from the results above." if write else "No more searching. Answer now in two or three sentences from the results above, or say it was not found."})
        cap, model.max_tokens = getattr(model, "max_tokens", None), (300 if tools and not last and not think and not write else getattr(model, "max_tokens", None)) 
        try:
            msg = await model.chat(messages, [] if last or not tools else tools, think=think, on_delta=on_delta)
        finally:
            model.max_tokens = cap
        if think and not (msg.get("content") or "").strip() and msg.get("_finish") in ("thinking_limit", "length"):
            await emit("(thinking cut short; asking for the answer)")
            notes = (msg.get("reasoning_content") or "(none)")[-4000:]
            msg = await model.chat(messages + [{"role": "user", "content": f"Your notes so far:\n{notes}\n\nThat is enough thinking. Answer now."}], [], think=False, on_delta=on_delta)
        calls = (msg.get("tool_calls") or []) if tools and not last else []
        if tools and not last and not calls and (c := parse_text_call(msg.get("content"))):
            calls = [c]
        if tools and not last and not calls and "grep" in offered and (pat := suggested_grep(msg.get("content"))) and pat not in grepped:
            await emit("(the model suggested a grep instead of calling it; running it)")
            calls = [{"id": "text", "function": {"name": "grep", "arguments": {"pattern": pat}}}]
        if not calls and tools and not last and msg.get("_finish") == "length":  # the tool-call token cap cut an answer short: ask again without it
            msg = await model.chat(messages, [], think=think, on_delta=on_delta)
        if not calls:
            answer = strip_echo(msg.get("content") or "")
            if tools and (bad := unverified(answer, seen)):
                answer += f"\n\n(Not in any search result, so check before trusting: {', '.join(bad)})"
            return answer
        name, args = calls[0]["function"]["name"], calls[0]["function"]["arguments"]
        messages.append({"role": "assistant", "content": ""})
        if name not in offered:
            messages.append({"role": "user", "content": f"The tool {name} is not available. Use one of: {', '.join(sorted(offered))}."})
            continue
        try:
            args = json.loads(args, strict=False) if isinstance(args, str) else dict(args)
        except ValueError:
            messages.append({"role": "user", "content": "That tool call was not valid JSON. Call the tool again with valid JSON arguments."})
            continue
        if scope == "file" or name == "grep":  # file scope stays in this file; codebase greps search the whole project (a small model otherwise narrows to the open file)
            args["path"] = path if scope == "file" else "."
        if name == "read_range":
            args["text"] = buffer  # the editor buffer, saved or not
        if name == "grep":
            args["pattern"] = plain_pattern(args.get("pattern"))
        if name == "grep" and len(args.get("pattern") or "") < 3:
            messages.append({"role": "user", "content": "That pattern is too short. Search for an identifier or a word of at least 3 characters."})
            continue
        if name == "grep" and args.get("pattern") in grepped:  # the same search again finds the same lines
            messages.append({"role": "user", "content": f"You already searched for {args.get('pattern')!r}. Use a different pattern, or answer from the results you have."})
            continue
        await emit(f"tool {name}({', '.join(f'{k}={str(v)[:60]!r}' for k, v in args.items() if k != 'text')})")
        res = await session.call_tool(name, args)
        raw = res.content[0].text
        seen.update(re.findall(r"^([\w./-]+\.\w+:\d+):", json.loads(raw).get("text", "") if raw.startswith("{") else "", re.M))  # grep hits are path:line:
        if name == "read_range":
            seen.update(f"{args.get('path')}:{n}" for n in range(args.get("start", 0), args.get("end", 0) + 1))
        if name == "grep":
            grepped.add(args.get("pattern"))
        for _ in range(2 if name == "grep" and raw.startswith("{") else 0):  # a result cut at the tool's cap: follow the cursor here, because models ignore "more results"
            got = json.loads(raw)
            if not got.get("next_cursor"):
                break
            more = json.loads((await session.call_tool("grep", args | {"cursor": got["next_cursor"]})).content[0].text)
            raw = json.dumps({"text": got["text"] + more["text"], "next_cursor": more.get("next_cursor")})
        if name == "grep" and raw.startswith("{") and not json.loads(raw).get("text", "").strip() and (parts := pattern_parts(args["pattern"])) and parts not in grepped:
            await emit(f"(no matches for {args['pattern']!r}; searching its words instead: {parts})")
            args["pattern"], grepped = parts, grepped | {parts}
            raw = (await session.call_tool("grep", args)).content[0].text
            seen.update(re.findall(r"^([\w./-]+\.\w+:\d+):", json.loads(raw).get("text", ""), re.M))
        messages.append({"role": "user", "content": grep_feedback(args.get("pattern"), raw) if name == "grep" else f"Tool result: {raw[:2000]}"})
    return ""


async def _lines(session, path, lock, buffer):
    r = await session.call_tool("read_range", {"path": path, "start": lock.start, "end": lock.end, "text": buffer})
    return [l.split(": ", 1)[1] if ": " in l else "" for l in json.loads(r.content[0].text)["text"].split("\n")[1:]]
