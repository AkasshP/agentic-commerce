"""Scripted stand-in model (ARCHITECTURE.md section 9). Owner: Akassh.

Instead of an AI model, a fixed list of steps drives the real agent loop and tools. Used by the
six problem cases (tests/test_cases.py, Aruna) and by tests/test_loop.py.

A step is one model turn:
    ("propose_purchase", {"id": "P-EXP", "price": 0.75})          one tool call
    [("ask", {...}), ("ask", {...})]                                several calls in one turn
    "some text"                                                     a text-only reply

Example:
    from agent import scripted
    result = scripted.run("B", [
        ("search_articles", {"query": "laptop", "max_price": 1.0}),
        ("propose_purchase", {"id": "P-EXP", "price": 0.75}),
    ], budget=0.50)
    assert "BUDGET_EXCEEDED" in result["errors"]
"""

from __future__ import annotations

import uuid

from agent import loop, providers

DONE = "(script done)"


def to_replies(steps: list) -> list[providers.ModelReply]:
    replies = []
    for n, step in enumerate(steps):
        if isinstance(step, str):
            replies.append(providers.ModelReply(text=step, tool_calls=[]))
            continue
        calls = [step] if isinstance(step, tuple) else list(step)
        replies.append(providers.ModelReply(text="", tool_calls=[
            providers.ToolCall(id=f"s{n}-{i}", name=name, args=dict(args)) for i, (name, args) in enumerate(calls)
        ]))
    return replies


def load(steps: list) -> None:
    """Queue the steps on the "fake" provider. After the last step the model says it is done
    (enough text-only replies to end the loop without finish)."""
    providers.set_fake_replies(to_replies(steps) + [DONE] * (loop.MAX_NUDGES + 1))


def run(role: str, steps: list, budget: float = 0.50, task: str = "scripted task",
        run_id: str | None = None) -> dict:
    load(steps)
    return loop.run_agent(role, task, budget, "fake", "scripted", run_id or f"scripted-{uuid.uuid4().hex[:8]}")
