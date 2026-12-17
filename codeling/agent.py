"""Agent loop. Talks to the model (OpenAI-compatible llama-server) and to the MCP tool server.
The lock/base_hash/mode are injected here, in code; the model never sees or controls them."""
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
THINK_NOTE = (" First think briefly: a few sentences on what the new code must do, and no more than that. "
              "Never write out the full code while thinking; when you know what to do, call the tool.")
LINES_FROM_ONE = " Line numbers start at 1: the first line of a file is line 1, not 0."
EDIT_TOOLS = {"edit_range", "insert_after", "insert_at_top", "delete_lines"}


DEFAULT_THINK = 1024  # token budget used when a client just says think=true


class Model:
    def __init__(self, url="http://localhost:8080", stop=("</tool_call>",)):
        self.url, self.stop = url, list(stop)
        self.max_tokens = None  # experiments set a fixed cap; None keeps the default (thinking budget + 1500)

    async def chat(self, messages, tools, think=False, on_delta=None) -> dict:
        """Streams the reply. on_delta(kind, text) sees every fragment as it arrives: kind is thinking | content | tool."""
        budget = DEFAULT_THINK if think is True else int(think or 0)  # `think` is a token budget for the reasoning; 0 = off
        limit = budget * 4  # chars of reasoning we allow, at about 4 chars per token
        body = {"messages": messages, "temperature": 0.2, "max_tokens": self.max_tokens or (budget + 1500 if budget else 1024), "stop": self.stop,
                "chat_template_kwargs": {"enable_thinking": bool(budget)}, "stream": True} | ({"tools": tools} if tools else {})
        content, reasoning, calls, finish = "", "", {}, None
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


async def run_agent(model, session, tools, prompt, lock, path, buffer, emit, max_steps=6, think=False, edit="replace", fail_limit=2, force=None, ctx=None, fmt="tool"):
    """Returns a proposal dict, or None. `buffer` is the editor's text (what the user sees, saved or not); `lock` is a locks.Lock.
    After `fail_limit` failed attempts in a row, if the last syntax-error draft exists it is returned with `malformed` set,
    so the user can fix it by hand instead of getting nothing. `force` is an asyncio.Event: when set, the model's thinking is cut short."""
    base_hash, strict = text_hash(buffer), lock.mode == "strict"
    block = fmt == "block" and edit in ("replace", "insert")  # the model writes a code block and no tool call; the edit is made here, over the locked lines
    shown = [] if block else tools
    code = "\n".join(await _lines(session, path, lock, buffer))
    note = THINK_NOTE.replace("call the tool", "write the code block") if block else THINK_NOTE
    messages = [
        {"role": "system", "content": ("" if think else "/no_think ") + (BLOCK_SYSTEM if block else SYSTEMS[edit]) + LINES_FROM_ONE + (note if think else "")},
        {"role": "user", "content": f"File {path}, locked lines {lock.start}-{lock.end}:\n```\n{code}\n```\n{context(buffer, lock) if ctx is None else ctx}Task: {prompt}"},
    ]
    fails, draft = 0, None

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
            if code := fenced_code(msg.get("content")):
                calls = [{"id": "0", "function": {"name": "edit_range", "arguments": {"new_text": code}}}]
            else:
                fails += 1
                await emit(f"no code block in the reply (finish_reason={msg.get('_finish')}, content={(msg.get('content') or '')[:300]!r})")
                messages += [{"role": "assistant", "content": msg.get("content") or ""}, {"role": "user", "content": "There was no code block. Reply with the new code in one ```python block."}]
                continue
        if not calls and (c := parse_text_call(msg.get("content"))):
            calls = [c]
        if not calls and think and (c := parse_text_call(msg.get("reasoning_content"))):  # thinking mode often writes the call inside its reasoning
            await emit("(the model wrote its tool call inside its thinking; using it)")
            calls = [c]
        if not calls and edit == "replace" and (code := fenced_code(msg.get("content"))):  # a model that answers with a code block instead of calling the tool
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
            return data["proposal"]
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


async def ask(model, session, prompt, lock, path, buffer, emit, think=False, force=None, ctx=None):
    """Ask mode: answer a question about the selected lines. No tools, no edit, nothing is proposed. Returns the answer text."""
    code = "\n".join(await _lines(session, path, lock, buffer))
    messages = [{"role": "system", "content": ("" if think else "/no_think ") + ASK_SYSTEM + (" First think briefly, then answer." if think else "")},
                {"role": "user", "content": f"File {path}, selected lines {lock.start}-{lock.end}:\n```\n{code}\n```\n{context(buffer, lock) if ctx is None else ctx}Question: {prompt}"}]

    async def on_delta(sub, text):
        await emit(text, "stream", sub=sub)
        return sub == "thinking" and force is not None and force.is_set()

    force and force.clear()
    msg = await model.chat(messages, [], think=think, on_delta=on_delta)
    if think and not (msg.get("content") or "").strip() and msg.get("_finish") in ("thinking_limit", "length"):
        await emit("(thinking cut short; asking for the answer)")
        notes = (msg.get("reasoning_content") or "(none)")[-4000:]
        msg = await model.chat(messages + [{"role": "user", "content": f"Your notes so far:\n{notes}\n\nThat is enough thinking. Answer now."}], [], think=False, on_delta=on_delta)
    return (msg.get("content") or "").strip()


async def _lines(session, path, lock, buffer):
    r = await session.call_tool("read_range", {"path": path, "start": lock.start, "end": lock.end, "text": buffer})
    return [l.split(": ", 1)[1] if ": " in l else "" for l in json.loads(r.content[0].text)["text"].split("\n")[1:]]
