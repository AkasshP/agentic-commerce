"""Agent registry: a model drafts a short brief per agent; Python validates it. Owner: Akassh.

The brief is only {name, goal, search_queries, max_budget}. It can never change rules, tools,
wallets, providers or limits: those come from config.py, rules.py, .env and the wallet pool.
Agents are saved in runs/agents.json. public() is what the UI and API may see.
"""

from __future__ import annotations

import json
import os
import re

import config
from agent import providers, wallets

BRIEF_SYSTEM = """You draft short briefs for two shopping agents that work on a test network.
Agent A searches OUR article catalog, buys paid articles within budget and sells short answers
about them. Agent B needs a few facts and prefers a cheap answer pass from Agent A.
Reply with JSON only, no other text:
{"A": {"name": "...", "goal": "...", "search_queries": ["..."], "max_budget": 0.0},
 "B": {"name": "...", "goal": "...", "search_queries": ["..."], "max_budget": 0.0}}
Names: 1-3 words. Goal: one sentence. 1-3 short search queries each. max_budget in USDC, at most
the user's budget."""

MAX_QUERIES = 3
NAME_RE = re.compile(r"[^A-Za-z0-9 _-]")


class RegistryError(Exception):
    """Bad user input (for example a budget over the per-task limit)."""


def _path() -> str:
    return os.path.join(config.RUNS_DIR, "agents.json")


def _units(x: float) -> int:
    return round(float(x) * 10 ** 6)


def check_budget(budget) -> float:
    try:
        value = float(budget)
    except (TypeError, ValueError):
        raise RegistryError(f"budget must be a number, got {budget!r}") from None
    if _units(value) <= 0 or _units(value) > _units(config.BUDGET_PER_TASK):
        raise RegistryError(f"budget must be more than 0 and at most {config.BUDGET_PER_TASK:.2f} USDC per task")
    return round(value, 6)


def _first_json(text: str) -> dict:
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end <= start:
        raise ValueError("no JSON object in model reply")
    data = json.loads(text[start:end + 1])
    if not isinstance(data, dict):
        raise ValueError("model reply is not a JSON object")
    return data


def _clean_brief(raw, role: str, task: str, budget: float) -> dict:
    raw = raw if isinstance(raw, dict) else {}
    name = NAME_RE.sub("", str(raw.get("name") or "")).strip()[:32] or f"Agent {role}"
    goal = " ".join(str(raw.get("goal") or "").split())[:240] or task[:240]
    queries = raw.get("search_queries")
    if not isinstance(queries, list):
        queries = []
    queries = [" ".join(str(q).split())[:80] for q in queries if str(q).strip()][:MAX_QUERIES]
    if not queries:
        queries = [" ".join(task.split())[:80]]
    try:
        max_budget = float(raw.get("max_budget"))
    except (TypeError, ValueError):
        max_budget = budget
    clamped = _units(max_budget) > _units(budget) or _units(max_budget) <= 0
    if clamped:
        max_budget = budget
    return {"name": name, "goal": goal, "search_queries": queries,
            "max_budget": round(max_budget, 6), "budget_clamped": clamped}


def draft_briefs(task: str, budget: float, provider: str, model: str, complete_fn=None) -> tuple[dict, str]:
    """({"A": brief, "B": brief}, drafted_by). drafted_by is "model" or "fallback: <why>"."""
    complete_fn = complete_fn or providers.complete
    user = f"User task: {task}\nUser budget per agent: {budget:.2f} USDC"
    try:
        data = _first_json(complete_fn(provider, model, BRIEF_SYSTEM, user))
        drafted_by = "model"
    except Exception as e:  # model error or unreadable reply: safe defaults, same validation
        data, drafted_by = {}, f"fallback: {type(e).__name__}"
    briefs = {role: _clean_brief(data.get(role), role, task, budget) for role in ("A", "B")}
    if briefs["A"]["name"].lower() == briefs["B"]["name"].lower():
        briefs["B"]["name"] = (briefs["B"]["name"][:30] + " B").strip()
    return briefs, drafted_by


def create_agents(task: str, budget, settings: dict, complete_fn=None) -> dict:
    """settings: {"A": (provider, model), "B": (provider, model)} from .env (main.agent_settings()).

    Agent A's provider/model drafts both briefs. Each agent then gets its own pool wallet.
    """
    task = " ".join(str(task or "").split())
    if not task:
        raise RegistryError("task prompt is empty")
    budget = check_budget(budget)
    briefs, drafted_by = draft_briefs(task, budget, *settings["A"], complete_fn=complete_fn)
    agents = {}
    for role in ("A", "B"):
        others = {briefs[r]["name"] for r in ("A", "B") if r != role}
        wallet = wallets.assign(briefs[role]["name"], protect=others)
        provider, model = settings[role]
        agents[role] = {"role": role, **briefs[role], "provider": provider, "model": model,
                        "address": wallet["address"], "key_env": wallet["key_env"]}
    record = {"task": task, "budget": budget, "drafted_by": drafted_by, "agents": agents}
    os.makedirs(config.RUNS_DIR, exist_ok=True)
    with open(_path(), "w", encoding="utf-8") as f:
        json.dump(record, f, indent=2)
    return record


def load() -> dict | None:
    try:
        with open(_path(), encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def public(record: dict | None) -> dict | None:
    """What the UI/API may show: no env var names, nothing secret."""
    if not record:
        return None
    agents = {role: {k: v for k, v in a.items() if k != "key_env"} for role, a in record["agents"].items()}
    return {**{k: v for k, v in record.items() if k != "agents"}, "agents": agents}
