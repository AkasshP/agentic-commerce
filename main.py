"""Run orchestration (ARCHITECTURE.md sections 4 and 10, AK-4). Owner: Akassh.

    python main.py demo                     A buys P-2 and sells passes, B buys a pass and asks, report
    python main.py agent A|B --task "..."   one agent run

Providers and models come from .env: AGENT_A_PROVIDER, AGENT_A_MODEL, AGENT_B_PROVIDER, AGENT_B_MODEL.
A and B must use different providers. The A service subprocess is always stopped on exit.
"""

from __future__ import annotations

import argparse
import atexit
import os
import signal
import sys
from datetime import datetime, timezone

import httpx
from dotenv import load_dotenv

import config
from agent import loop, tools
from logkit import log_event

TASK_A = ("Find a paid review of beginner laptops under $800 (search for 'beginner laptop review'). "
          "Tell me the best pick for a student and its battery life. If the article allows it, "
          "sell short answers about it to other agents.")
TASK_B = ("I need three facts: the best beginner laptop under $800 for a student, its battery life, "
          "and its weight. Spend as little as you can.")


class StartError(Exception):
    """Refuse to start, with a message for the user."""


def agent_settings() -> dict:
    """{"A": (provider, model), "B": (provider, model)} from .env; the two must not be the same model."""
    load_dotenv()
    settings = {}
    for role in ("A", "B"):
        provider = os.getenv(f"AGENT_{role}_PROVIDER", "").strip().lower()
        model = os.getenv(f"AGENT_{role}_MODEL", "").strip()
        if not provider or not model:
            raise StartError(f"Set AGENT_{role}_PROVIDER and AGENT_{role}_MODEL in .env")
        settings[role] = (provider, model)
    # Two different agents: different providers, or the same provider with different models
    # (for example two NVIDIA-hosted models). The same model on both sides is refused.
    if settings["A"] == settings["B"]:
        raise StartError(f"Agent A and Agent B must use different AI providers or different models "
                         f"(both are {settings['A'][0]!r} / {settings['A'][1]!r}). Change AGENT_B_MODEL in .env.")
    return settings


def check_network() -> None:
    """config.load_network() refuses mainnet unless MAINNET_NOTE_SENT is set."""
    try:
        config.load_network()
    except SystemExit:
        raise
    except Exception as e:
        raise StartError(f"network config: {e}") from None


def check_site() -> None:
    try:
        r = httpx.get(f"{config.SITE_URL}/catalog", params={"q": "", "max_price": 0}, timeout=3.0)
        r.raise_for_status()
    except httpx.HTTPError:
        raise StartError(f"Paywall site is not running at {config.SITE_URL}. "
                         f"Start it with: uvicorn site.app:app --port 8000") from None


def new_run_id(kind: str) -> str:
    return f"{kind}-{datetime.now(timezone.utc).strftime('%Y%m%d-%H%M%S')}"


def print_result(result: dict) -> None:
    print(f"\nAgent {result['agent']}: {result['status']} | tool calls {result['tool_calls']} | "
          f"spent {result['spent']:.2f} USDC | receipts {len(result['receipts'])}")
    if result["errors"]:
        print(f"  tool errors: {', '.join(result['errors'])}")
    if result.get("model_error"):
        print(f"  model error: {result['model_error']}")
    if result["summary"]:
        print(f"  summary: {result['summary']}")


def print_report(run_id: str, results: list) -> None:
    try:
        import report
    except ImportError:  # report.py comes in AK-5
        print(f"\n(report.py not written yet; run {run_id})")
        for r in results:
            print_result(r)
        return
    print(report.render(run_id))


def run_one(role: str, task: str, settings: dict, run_id: str) -> dict:
    provider, model = settings[role]
    print(f"\n=== Agent {role} ({provider} / {model}) run {run_id} ===")
    log_event(run_id, role, "agent_start", {"provider": provider, "model": model, "task": task},
              {"address": wallet_address(role)})
    result = loop.run_agent(role, task, config.BUDGET_PER_TASK, provider, model, run_id)
    log_event(run_id, role, "agent_end", {}, {"status": result.get("status")})
    print_result(result)
    return result


def wallet_address(role: str) -> str | None:
    """Public address only (for the dashboard); the key stays inside wallet.py."""
    try:
        return tools.wallet_mod.Wallet(f"AGENT_{role}_PRIVATE_KEY").address
    except Exception:
        return None


def cmd_demo() -> int:
    settings = agent_settings()
    check_network()
    check_site()
    run_id = new_run_id("demo")
    results = [run_one("A", TASK_A, settings, run_id)]
    results.append(run_one("B", TASK_B, settings, run_id))
    tools.stop_answer_service()
    print_report(run_id, results)
    return 0 if all(r["status"] == "finished" for r in results) else 1


def cmd_agent(role: str, task: str) -> int:
    settings = agent_settings()
    check_network()
    check_site()
    result = run_one(role, task, settings, new_run_id(f"agent{role}"))
    return 0 if result["status"] == "finished" else 1


def _on_sigterm(signum, frame):
    raise SystemExit(128 + signum)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Agentic Commerce: buy once, answer many (Base Sepolia testnet).")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("demo", help="run Agent A, then Agent B, then print the report")
    one = sub.add_parser("agent", help="run one agent")
    one.add_argument("role", choices=["A", "B"])
    one.add_argument("--task", required=True)
    args = parser.parse_args(argv)

    atexit.register(tools.stop_answer_service)
    signal.signal(signal.SIGTERM, _on_sigterm)
    try:
        if args.command == "demo":
            return cmd_demo()
        return cmd_agent(args.role, args.task)
    except StartError as e:
        print(f"Refusing to start: {e}", file=sys.stderr)
        return 2
    finally:
        tools.stop_answer_service()


if __name__ == "__main__":
    sys.exit(main())
