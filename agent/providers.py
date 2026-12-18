"""Model providers for the agents (ARCHITECTURE.md section 7.8). Owner: Akassh.

Two public functions:
    chat(provider, model, system, messages, tools) -> ModelReply   # agent loop
    complete(provider, model, system, user) -> str                 # A service answers

Providers: "anthropic", "openai", "ollama" (local open-source models through Ollama's
OpenAI-compatible endpoint, OLLAMA_BASE_URL, default http://localhost:11434/v1), "nvidia"
(open models on NVIDIA's hosted endpoints, NVIDIA_API_KEY, NVIDIA_BASE_URL default
https://integrate.api.nvidia.com/v1), and "fake" (scripted replies for tests).

Provider-neutral formats used by the rest of the code:

  Tool schema (what agent/tools.py schemas() returns):
      {"name": str, "description": str, "parameters": <JSON schema object>}
      ("input_schema" is accepted as an alias for "parameters".)

  Messages (what agent/loop.py keeps):
      {"role": "user", "content": str}
      {"role": "assistant", "reply": ModelReply}      # exactly as chat() returned it
      {"role": "tool", "tool_call_id": str, "content": str | dict}
      A tool result dict containing "error" is sent to the model as an error result.

Never put private keys or wallet objects into messages: everything here goes to a model.
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from typing import Any

from dotenv import load_dotenv

load_dotenv()

MAX_TOKENS = 16000

# Models that accept Anthropic's server-side refusal fallback ("fallbacks": "default").
_FALLBACK_MODELS = {"claude-fable-5-2", "claude-fable-5-1", "claude-opus-5-5", "claude-opus-5", "claude-sonnet-5-5"}
_FALLBACK_BETA = "server-side-fallback-2026-07-01"


@dataclass
class ToolCall:
    id: str
    name: str
    args: dict


@dataclass
class ModelReply:
    text: str
    tool_calls: list[ToolCall]
    # Provider's own assistant content, sent back unchanged on the next turn
    # (Anthropic needs its thinking blocks replayed as-is). Optional; not part of the contract.
    raw: Any = field(default=None, repr=False, compare=False)


class ProviderError(Exception):
    """A model call failed (network, auth, rate limit, bad request). Message never contains keys."""


# ---------------------------------------------------------------- public API

def chat(provider: str, model: str, system: str, messages: list, tools: list) -> ModelReply:
    if provider == "anthropic":
        return _anthropic_chat(model, system, messages, tools)
    if provider == "openai":
        return _openai_chat(model, system, messages, tools)
    if provider == "ollama":
        return _openai_chat(model, system, messages, tools, client=_ollama(), name="ollama")
    if provider == "nvidia":
        return _openai_chat(model, system, messages, tools, client=_nvidia(), name="nvidia")
    if provider == "fake":
        return _fake_next("chat", model=model, system=system, messages=messages, tools=tools)
    raise ValueError(f"unknown provider: {provider!r}")


# NVIDIA's reasoning models think before every reply (seconds per call). One-shot text replies
# (briefs, answers, recommended questions) do not need it; agent tool decisions keep it.
NVIDIA_NO_THINKING = {"chat_template_kwargs": {"enable_thinking": False}}


def complete(provider: str, model: str, system: str, user: str) -> str:
    messages = [{"role": "user", "content": user}]
    if provider == "nvidia" and os.getenv("NVIDIA_COMPLETE_THINKING", "").strip() not in ("1", "true"):
        return _openai_chat(model, system, messages, [], client=_nvidia(), name="nvidia",
                            extra_body=NVIDIA_NO_THINKING).text
    reply = chat(provider, model, system, messages, [])
    return reply.text


# ---------------------------------------------------------------- shared helpers

def _schema_params(tool: dict) -> dict:
    params = tool.get("parameters") or tool.get("input_schema") or {"type": "object", "properties": {}}
    return params


def _result_text(content: Any) -> str:
    return content if isinstance(content, str) else json.dumps(content)


def _is_error(content: Any) -> bool:
    if isinstance(content, dict):
        return "error" in content
    if isinstance(content, str):
        try:
            return "error" in json.loads(content)
        except (ValueError, TypeError):
            return False
    return False


# ---------------------------------------------------------------- anthropic

_anthropic_client = None


def _anthropic():
    global _anthropic_client
    if _anthropic_client is None:
        import anthropic
        _anthropic_client = anthropic.Anthropic()  # ANTHROPIC_API_KEY from .env / environment
    return _anthropic_client


def _anthropic_tools(tools: list) -> list:
    return [{"name": t["name"], "description": t.get("description", ""), "input_schema": _schema_params(t)}
            for t in tools]


def _anthropic_assistant_content(reply: ModelReply) -> list:
    if reply.raw is not None:
        return reply.raw
    blocks: list = []
    if reply.text:
        blocks.append({"type": "text", "text": reply.text})
    for c in reply.tool_calls:
        blocks.append({"type": "tool_use", "id": c.id, "name": c.name, "input": c.args})
    return blocks


def _anthropic_messages(messages: list) -> list:
    out: list = []
    for m in messages:
        role = m["role"]
        if role == "user":
            out.append({"role": "user", "content": m["content"]})
        elif role == "assistant":
            out.append({"role": "assistant", "content": _anthropic_assistant_content(m["reply"])})
        elif role == "tool":
            block = {"type": "tool_result", "tool_use_id": m["tool_call_id"],
                     "content": _result_text(m["content"])}
            if _is_error(m["content"]):
                block["is_error"] = True
            # All results for one assistant turn go into ONE user message.
            prev = out[-1] if out else None
            if prev and prev["role"] == "user" and isinstance(prev["content"], list) \
                    and prev["content"] and prev["content"][0].get("type") == "tool_result":
                prev["content"].append(block)
            else:
                out.append({"role": "user", "content": [block]})
        else:
            raise ValueError(f"unknown message role: {role!r}")
    return out


def _anthropic_chat(model: str, system: str, messages: list, tools: list) -> ModelReply:
    import anthropic

    params: dict = {"model": model, "max_tokens": MAX_TOKENS, "messages": _anthropic_messages(messages)}
    if system:
        params["system"] = system
    if tools:
        params["tools"] = _anthropic_tools(tools)
    try:
        if model in _FALLBACK_MODELS:
            resp = _anthropic().beta.messages.create(betas=[_FALLBACK_BETA], fallbacks="default", **params)
        else:
            resp = _anthropic().messages.create(**params)
    except anthropic.APIStatusError as e:
        raise ProviderError(f"anthropic {e.status_code}: {e.message}") from None
    except anthropic.APIConnectionError:
        raise ProviderError("anthropic: connection error") from None

    if resp.stop_reason == "refusal":
        # No usable content; the loop sees an empty reply and can stop or retry.
        return ModelReply(text="", tool_calls=[], raw=resp.content)

    text = "".join(b.text for b in resp.content if b.type == "text")
    calls = [ToolCall(id=b.id, name=b.name, args=dict(b.input or {}))
             for b in resp.content if b.type == "tool_use"]
    return ModelReply(text=text, tool_calls=calls, raw=resp.content)


# ---------------------------------------------------------------- openai

_openai_client = None


def _openai():
    global _openai_client
    if _openai_client is None:
        import openai
        _openai_client = openai.OpenAI()  # OPENAI_API_KEY from .env / environment
    return _openai_client


def _openai_tools(tools: list) -> list:
    return [{"type": "function",
             "function": {"name": t["name"], "description": t.get("description", ""),
                          "parameters": _schema_params(t)}}
            for t in tools]


def _openai_messages(system: str, messages: list) -> list:
    out: list = [{"role": "system", "content": system}] if system else []
    for m in messages:
        role = m["role"]
        if role == "user":
            out.append({"role": "user", "content": m["content"]})
        elif role == "assistant":
            r: ModelReply = m["reply"]
            msg: dict = {"role": "assistant", "content": r.text or None}
            if r.tool_calls:
                msg["tool_calls"] = [{"id": c.id, "type": "function",
                                      "function": {"name": c.name, "arguments": json.dumps(c.args)}}
                                     for c in r.tool_calls]
            out.append(msg)
        elif role == "tool":
            out.append({"role": "tool", "tool_call_id": m["tool_call_id"],
                        "content": _result_text(m["content"])})
        else:
            raise ValueError(f"unknown message role: {role!r}")
    return out


def _openai_chat(model: str, system: str, messages: list, tools: list,
                 client=None, name: str = "openai", extra_body: dict | None = None) -> ModelReply:
    import openai

    params: dict = {"model": model, "messages": _openai_messages(system, messages)}
    if tools:
        params["tools"] = _openai_tools(tools)
    if extra_body:
        params["extra_body"] = extra_body
    try:
        resp = (client or _openai()).chat.completions.create(**params)
    except openai.APIStatusError as e:
        raise ProviderError(f"{name} {e.status_code}: {e.message}") from None
    except openai.APIConnectionError:
        raise ProviderError(f"{name}: connection error") from None

    msg = resp.choices[0].message
    calls = []
    for i, tc in enumerate(msg.tool_calls or []):
        try:
            args = json.loads(tc.function.arguments or "{}")
        except ValueError:
            args = {"_invalid_json": tc.function.arguments}
        calls.append(ToolCall(id=tc.id or f"{name}-call-{i}", name=tc.function.name,
                              args=args if isinstance(args, dict) else {}))
    text = _strip_think(msg.content or "")
    if not calls and tools and name == "ollama":
        text, calls = _text_tool_calls(text, {t["name"] for t in tools})
    return ModelReply(text=text, tool_calls=calls)


# ---------------------------------------------------------------- ollama (local open-source models)

_ollama_client = None
_THINK = re.compile(r"<think>.*?</think>\s*", re.DOTALL)


def _ollama():
    global _ollama_client
    if _ollama_client is None:
        import openai
        base_url = os.getenv("OLLAMA_BASE_URL", "").strip() or "http://localhost:11434/v1"
        _ollama_client = openai.OpenAI(base_url=base_url, api_key="ollama")  # Ollama ignores the key
    return _ollama_client


# ---------------------------------------------------------------- nvidia (hosted open models)

_nvidia_client = None


def _nvidia():
    global _nvidia_client
    if _nvidia_client is None:
        import openai
        key = os.getenv("NVIDIA_API_KEY", "").strip()
        if not key:
            raise ProviderError("nvidia: set NVIDIA_API_KEY in .env (free key from build.nvidia.com)")
        base_url = os.getenv("NVIDIA_BASE_URL", "").strip() or "https://integrate.api.nvidia.com/v1"
        _nvidia_client = openai.OpenAI(base_url=base_url, api_key=key)
    return _nvidia_client


def _json_objects(text: str):
    """Yield (start, end, obj) for each top-level JSON object in text."""
    dec, i = json.JSONDecoder(), 0
    while (i := text.find("{", i)) != -1:
        try:
            obj, end = dec.raw_decode(text, i)
        except ValueError:
            i += 1
            continue
        yield i, end, obj
        i = end


def _text_tool_calls(text: str, names: set) -> tuple[str, list]:
    """Small local models (llama3.1:8b) often WRITE a tool call as JSON text instead of making one:
    {"name": "propose_purchase", "parameters": {...}}. Turn those into real tool calls for offered
    tools only; Python still checks every call exactly as before."""
    calls, keep, last = [], [], 0
    for start, end, obj in _json_objects(text):
        if isinstance(obj, dict) and obj.get("name") in names:
            args = obj.get("parameters", obj.get("arguments", {}))
            if isinstance(args, str):
                try:
                    args = json.loads(args)
                except ValueError:
                    args = {}
            calls.append(ToolCall(id=f"ollama-text-{len(calls)}", name=obj["name"],
                                  args=args if isinstance(args, dict) else {}))
            keep.append(text[last:start])
            last = end
    keep.append(text[last:])
    return ("".join(keep).strip() if calls else text), calls


def _strip_think(text: str) -> str:
    """Reasoning models (qwen3, deepseek-r1) may put <think>...</think> before the answer."""
    return _THINK.sub("", text).strip() if "<think>" in text else text


# ---------------------------------------------------------------- fake (tests)

fake_replies: list = []   # queue of ModelReply | str | {"text":..., "tool_calls":[{"name","args"[,"id"]}]}
fake_calls: list = []     # every fake chat()/complete() call, for assertions (e.g. "no model call made")


def set_fake_replies(replies: list) -> None:
    """Replace the fake queue and clear the call record."""
    fake_replies[:] = list(replies)
    fake_calls.clear()


def _to_reply(item: Any, n: int) -> ModelReply:
    if isinstance(item, ModelReply):
        return item
    if isinstance(item, str):
        return ModelReply(text=item, tool_calls=[])
    if isinstance(item, dict):
        calls = [ToolCall(id=c.get("id", f"fake-{n}-{i}"), name=c["name"], args=dict(c.get("args", {})))
                 for i, c in enumerate(item.get("tool_calls", []))]
        return ModelReply(text=item.get("text", ""), tool_calls=calls)
    raise TypeError(f"bad fake reply: {item!r}")


def _fake_next(kind: str, **kwargs) -> ModelReply:
    kwargs["messages"] = list(kwargs.get("messages") or [])  # snapshot: the loop keeps appending
    fake_calls.append({"kind": kind, **kwargs})
    if not fake_replies:
        raise ProviderError("fake provider: no replies left")
    return _to_reply(fake_replies.pop(0), len(fake_calls))
