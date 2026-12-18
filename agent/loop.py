"""Agent loop (ARCHITECTURE.md section 7.8). Owner: Akassh.

run_agent asks the model for tool calls, runs each through agent/tools.py, and feeds the results
(errors included) back so the model can choose again. It stops when finish() is accepted, when the
tool-call limit is hit, or when the model stops calling tools.
"""

from __future__ import annotations

import dataclasses

import config
import rules
from agent import providers, tools
from logkit import log_event

SYSTEM_A = """You are Agent A, a buyer and seller of short answers. Use the tools to complete the user's task.
Rules: you cannot pay directly; use propose_purchase. Stay within the budget. Only buy items
returned by search_articles in this run. After buying a useful article that allows answers,
you may call start_answer_service with a pass price between 0.01 and 0.15. Never paste article
text into finish. End with finish(summary) stating what you bought, what it cost and the answer."""

SYSTEM_B = """You are Agent B. You need a few facts, not a whole article. Use the tools. Prefer an answer pass
if it is cheaper than the article. Ask at most the questions you need. If you get a REDIRECT,
decide whether buying the original is worth it within your budget. End with finish(summary)."""

SYSTEM = {"A": SYSTEM_A, "B": SYSTEM_B}

# How many times the model may answer with text only before the run stops.
MAX_NUDGES = 1
SAY_LOG_CHARS = 300   # model text is logged short, for the dashboard; article text is never logged in full
NUDGE = "Continue the task with the tools. When you are done, call finish(summary)."


def run_agent(role: str, task: str, budget: float, provider: str, model: str, run_id: str) -> dict:
    if role not in SYSTEM:
        raise ValueError(f"unknown role: {role!r}")
    state = rules.RunState(agent=role, task_budget=min(budget, config.BUDGET_PER_TASK), seen={})
    tools.start_run(role, state, run_id, provider, model)

    messages: list = [{"role": "user", "content": f"{task}\n\nBudget: {state.task_budget:.2f} USDC."}]
    schemas = tools.schemas(role)
    status, finish, errors, nudges, model_error = "no_finish", None, [], 0, None

    try:
        while status == "no_finish":
            if state.tool_calls >= config.MAX_TOOL_CALLS:
                status = "tool_limit"
                break
            try:
                reply = providers.chat(provider, model, SYSTEM[role], messages, schemas)
            except providers.ProviderError as e:
                status, model_error = "model_error", str(e)
                break
            messages.append({"role": "assistant", "reply": reply})
            if reply.text.strip():
                log_event(run_id, role, "say", {}, {"text": reply.text.strip()[:SAY_LOG_CHARS]})

            if not reply.tool_calls:
                if nudges >= MAX_NUDGES:
                    break
                nudges += 1
                messages.append({"role": "user", "content": NUDGE})
                continue

            for call in reply.tool_calls:
                result = tools.dispatch(role, state, call.name, call.args)
                messages.append({"role": "tool", "tool_call_id": call.id, "content": result})
                if "error" in result:
                    errors.append(result["error"])
                    if result["error"] == "TOOL_LIMIT":
                        status = "tool_limit"
                elif call.name == "finish" and status == "no_finish":
                    status, finish = "finished", result
    finally:
        tools.end_run(state)

    return {
        "run_id": run_id,
        "agent": role,
        "status": status,                       # finished | tool_limit | no_finish | model_error
        "summary": finish["summary"] if finish else None,
        "tool_calls": state.tool_calls,
        "spent": round(state.spent, 6),
        "receipts": [dataclasses.asdict(r) for r in state.receipts],
        "errors": errors,
        "model_error": model_error,
    }
