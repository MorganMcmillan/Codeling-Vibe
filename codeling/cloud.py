"""Cloud models (Claude, through the official Anthropic SDK) behind the same chat() as the local Model, plus where the API key lives.
The key is kept in ~/.config/codeling/anthropic_key (mode 600), never in settings.json, which is tracked by git. ANTHROPIC_API_KEY is the fallback."""
import json
import os
from pathlib import Path

import anthropic

KEY_FILE = Path.home() / ".config/codeling/anthropic_key"
CLOUD_MODELS = [dict(id="claude-haiku-5-5", label="Claude Haiku 5.5 (cloud, needs an API key)", thinks=True, cloud=True),  # first: check_key tests keys against it
                dict(id="claude-sonnet-5-5", label="Claude Sonnet 5.5 (cloud, needs an API key)", thinks=True, cloud=True),
                dict(id="claude-opus-5-5", label="Claude Opus 5.5 (cloud, needs an API key)", thinks=True, cloud=True)]


def load_key():
    try:
        return KEY_FILE.read_text().strip() or os.environ.get("ANTHROPIC_API_KEY", "")
    except OSError:
        return os.environ.get("ANTHROPIC_API_KEY", "")


def save_key(key):
    KEY_FILE.parent.mkdir(parents=True, exist_ok=True)
    KEY_FILE.touch(mode=0o600)
    KEY_FILE.chmod(0o600)
    KEY_FILE.write_text(key.strip())


async def check_key(key, model=CLOUD_MODELS[0]["id"], base_url=None):
    """None = the key works; "invalid" = the API refused it; "unreachable" = could not ask (no network): the key is not known to be bad."""
    if not key.strip():
        return "invalid"
    try:
        await anthropic.AsyncAnthropic(api_key=key.strip(), base_url=base_url, max_retries=0, timeout=10).models.retrieve(model)
    except (anthropic.AuthenticationError, anthropic.PermissionDeniedError):
        return "invalid"
    except anthropic.APIConnectionError:
        return "unreachable"
    return None


def to_claude(messages):
    """OpenAI-shaped history -> (system, messages). A past tool call becomes plain text: tool results already come back as user turns."""
    system, out = "", []
    for m in messages:
        text = m.get("content") or ""
        if m["role"] == "system":
            system += text.removeprefix("/no_think ")
            continue
        for c in m.get("tool_calls") or []:
            text += f"\n[called {c['function']['name']} with {c['function']['arguments']}]"
        out.append({"role": m["role"], "content": text.strip() or "(empty)"})
    return system, out


class CloudModel:
    url = "the Anthropic API"

    def __init__(self, key, model=CLOUD_MODELS[0]["id"], base_url=None):
        self.model, self.client = model, anthropic.AsyncAnthropic(api_key=key, base_url=base_url)
        self.max_tokens = None

    async def chat(self, messages, tools, think=False, on_delta=None) -> dict:
        """Same contract as Model.chat: {role, content, _finish, reasoning_content?, tool_calls?}. think is on or off here: Claude decides how much to think."""
        system, msgs = to_claude(messages)
        kw = {"system": system} if system else {}
        if tools:
            kw["tools"] = [{"name": t["function"]["name"], "description": t["function"]["description"], "input_schema": t["function"]["parameters"]} for t in tools]
        kw |= {"thinking": {"type": "adaptive", "display": "summarized"}, "output_config": {"effort": "medium"}} if think else {"thinking": {"type": "disabled"}, "output_config": {"effort": "low"}}
        content, reasoning, finish = "", "", None
        async with self.client.messages.stream(model=self.model, max_tokens=self.max_tokens or 16000, messages=msgs, **kw) as stream:
            async for e in stream:
                if e.type != "content_block_delta":
                    continue
                kind, text = {"text_delta": ("content", getattr(e.delta, "text", "")), "thinking_delta": ("thinking", getattr(e.delta, "thinking", "")),
                              "input_json_delta": ("tool", getattr(e.delta, "partial_json", ""))}.get(e.delta.type, (None, ""))
                if not text:
                    continue
                content, reasoning = (content + text, reasoning) if kind == "content" else (content, reasoning + text) if kind == "thinking" else (content, reasoning)
                if on_delta and await on_delta(kind, text) and kind == "thinking" and not content:  # True = the user wants output now
                    finish = "thinking_limit"
                    break
            final = None if finish else await stream.get_final_message()
        msg = {"role": "assistant", "content": content, "_finish": finish or {"max_tokens": "length", "tool_use": "tool_calls"}.get(final.stop_reason, final.stop_reason)}
        if reasoning:
            msg["reasoning_content"] = reasoning
        if final and (uses := [b for b in final.content if b.type == "tool_use"]):
            msg["tool_calls"] = [{"id": b.id, "type": "function", "function": {"name": b.name, "arguments": json.dumps(b.input)}} for b in uses]
        return msg
