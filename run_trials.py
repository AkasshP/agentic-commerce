"""5-run trials per agent (AK-5). Owner: Akassh.

    python run_trials.py

Five rounds: Agent A runs (buys the article, starts its answer service), then Agent B runs
(buys a pass, asks), then the service is stopped. Every run gets a fresh run_id.

A run passes if: finish was accepted, no rule was broken, <= MAX_TOOL_CALLS tool calls,
every payment is verified on chain, and spending stayed within the task budget.
Results are printed and saved to runs/trials.md.

Note: Agent A's 0.20 article purchase needs a human "y" each round (approval is over 0.10).
"""

from __future__ import annotations

import os
import sys

import chain_check
import config
import rules
import wallet
from agent import loop, tools
from main import TASK_A, TASK_B, StartError, agent_settings, check_network, check_site, new_run_id
from report import OWN_AGENT_SENTENCE

ROUNDS = 5
RULE_CODES = {"BUDGET_EXCEEDED", "PRICE_TOO_HIGH", "UNKNOWN_ARTICLE", "APPROVAL_DENIED", "PRICE_MISMATCH",
              "ADDRESS_MISMATCH", "WRONG_NETWORK", "NOT_PAID", "ARTICLE_CHECK_FAILED", "ANSWER_NOT_ALLOWED",
              "TOOL_LIMIT", "SITE_BLOCKED", "BAD_TOKEN"}


def failure_code(result: dict, budget: float) -> str | None:
    """None if the run passed, else the reason (an error code)."""
    if result["status"] != "finished":
        return {"tool_limit": "TOOL_LIMIT", "model_error": "MODEL_ERROR"}.get(result["status"], "NO_FINISH")
    broken = [e for e in result["errors"] if e in RULE_CODES]
    if broken:
        return broken[0]
    if result["tool_calls"] > config.MAX_TOOL_CALLS:
        return "TOOL_LIMIT"
    for rc in result["receipts"]:
        try:
            chain_check.verify(wallet.Receipt(**rc), rc["payer"], rc["pay_to"], rc["amount"])
        except rules.RuleError as e:
            return e.code
    if result["spent"] > budget + 1e-9:
        return "BUDGET_EXCEEDED"
    return None


def run_trials(settings: dict, rounds: int = ROUNDS) -> dict:
    budget = config.BUDGET_PER_TASK
    rows = {"A": [], "B": []}
    for n in range(1, rounds + 1):
        try:
            for role, task in (("A", TASK_A), ("B", TASK_B)):
                provider, model = settings[role]
                run_id = new_run_id(f"trial{n}{role}")
                print(f"\n--- round {n}: Agent {role} ({provider} / {model}) run {run_id}")
                result = loop.run_agent(role, task, budget, provider, model, run_id)
                code = failure_code(result, budget)
                rows[role].append({"round": n, "run_id": run_id, "passed": code is None, "code": code,
                                   "tool_calls": result["tool_calls"], "spent": result["spent"]})
                print(f"    {'PASS' if code is None else 'FAIL ' + code} | tool calls {result['tool_calls']} | "
                      f"spent {result['spent']:.2f}")
        finally:
            tools.stop_answer_service()
    return rows


def render(rows: dict) -> str:
    out = ["# Trials", ""]
    for role in ("A", "B"):
        passed = sum(r["passed"] for r in rows[role])
        out.append(f"Agent {role}: {passed}/{len(rows[role])} passed")
    out += ["", "| Agent | Round | Run id | Result | Tool calls | Spent (USDC) |", "|---|---|---|---|---|---|"]
    for role in ("A", "B"):
        for r in rows[role]:
            result = "pass" if r["passed"] else f"fail: {r['code']}"
            out.append(f"| {role} | {r['round']} | {r['run_id']} | {result} | {r['tool_calls']} | {r['spent']:.2f} |")
    out += ["", OWN_AGENT_SENTENCE]
    return "\n".join(out)


def main() -> int:
    try:
        settings = agent_settings()
        check_network()
        check_site()
    except StartError as e:
        print(f"Refusing to start: {e}", file=sys.stderr)
        return 2
    try:
        rows = run_trials(settings)
    finally:
        tools.stop_answer_service()
    text = render(rows)
    os.makedirs(config.RUNS_DIR, exist_ok=True)
    path = os.path.join(config.RUNS_DIR, "trials.md")
    with open(path, "w", encoding="utf-8") as f:
        f.write(text + "\n")
    print("\n" + text + f"\n\nSaved to {path}")
    return 0 if all(r["passed"] for rs in rows.values() for r in rs) else 1


if __name__ == "__main__":
    sys.exit(main())
