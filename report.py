"""Run report (AK-5). Owner: Akassh.

    python report.py [run_id]      (default: the latest run in runs/log.jsonl)

Reads runs/log.jsonl, lists receipts with explorer links, re-checks each on chain with
chain_check.verify, and prints P&L per agent. Only payments confirmed on chain count.
"""

from __future__ import annotations

import json
import sys
from collections import defaultdict

import chain_check
import config
import rules
import wallet
from logkit import log_path

DASHBOARD_EVENTS = {"agent_start", "agent_end", "say", "decide"}   # logged for dashboard.py, not tool calls
OWN_AGENT_SENTENCE = "Trade between two agents built by this team, on Base Sepolia testnet. Not a real market."


def read_log(run_id: str | None = None) -> list[dict]:
    try:
        with open(log_path(), encoding="utf-8") as f:
            lines = [json.loads(line) for line in f if line.strip()]
    except FileNotFoundError:
        return []
    return lines if run_id is None else [l for l in lines if l["run_id"] == run_id]


def latest_run_id() -> str | None:
    lines = read_log()
    return lines[-1]["run_id"] if lines else None


def collect(run_id: str) -> dict:
    """Everything the report shows, as data (used by render() and run_trials.py)."""
    lines = [l for l in read_log(run_id) if l["tool"] not in DASHBOARD_EVENTS]
    receipts, addresses, asks, errors = [], {}, defaultdict(lambda: defaultdict(int)), defaultdict(list)

    for line in lines:
        agent, result = line["agent"], line["result"]
        if "receipt" in result:
            receipts.append({"agent": agent, "item": line["args"].get("id"), "receipt": result["receipt"],
                             "loss": "error" in result})
            addresses[result["receipt"]["payer"].lower()] = agent
        if line["tool"] == "start_answer_service" and result.get("status") == "started":
            addresses[result["offer"]["pay_to"].lower()] = agent
        if line["tool"] == "ask":
            asks[agent][result.get("status") or result.get("error", "error")] += 1
        if "error" in result:
            errors[agent].append(result["error"])

    for r in receipts:
        rc = r["receipt"]
        try:
            chain_check.verify(wallet.Receipt(**rc), rc["payer"], rc["pay_to"], rc["amount"])
            r["verified"], r["why"] = True, ""
        except rules.RuleError as e:
            r["verified"], r["why"] = False, e.code

    agents = sorted({l["agent"] for l in lines})
    pnl = {a: {"spent": 0.0, "earned": 0.0} for a in agents}
    for r in receipts:
        if not r["verified"]:
            continue
        rc = r["receipt"]
        pnl.setdefault(r["agent"], {"spent": 0.0, "earned": 0.0})["spent"] += rc["amount"]
        seller = addresses.get(rc["pay_to"].lower())
        if seller is not None and seller != r["agent"]:
            pnl.setdefault(seller, {"spent": 0.0, "earned": 0.0})["earned"] += rc["amount"]
    for v in pnl.values():
        v["net"] = v["earned"] - v["spent"]
        for k in v:
            v[k] = round(v[k], 6)

    return {"run_id": run_id, "agents": agents, "receipts": receipts, "pnl": pnl,
            "asks": {a: dict(c) for a, c in asks.items()}, "errors": dict(errors)}


def render(run_id: str) -> str:
    data = collect(run_id)
    explorer = config.load_network().explorer
    out = [f"=== Report for run {run_id} ==="]

    out.append("\nReceipts:")
    if not data["receipts"]:
        out.append("  (none)")
    for r in data["receipts"]:
        rc = r["receipt"]
        check = "verified on chain" if r["verified"] else f"NOT VERIFIED ({r['why']})"
        loss = "  [loss: paid but article check failed]" if r["loss"] else ""
        out.append(f"  Agent {r['agent']} paid {rc['amount']:.2f} USDC for {r['item']} to {rc['pay_to']}: "
                   f"{check}{loss}")
        out.append(f"    {explorer}{rc['tx_hash']}")

    out.append("\nP&L (test USDC, verified payments only):")
    for agent, v in sorted(data["pnl"].items()):
        out.append(f"  Agent {agent}: spent {v['spent']:.2f}  earned {v['earned']:.2f}  net {v['net']:+.2f}")

    if data["asks"]:
        out.append("\nQuestions:")
        for agent, counts in sorted(data["asks"].items()):
            parts = [f"{counts.get(k, 0)} {k}" for k in ("answer", "no_answer", "redirect")]
            parts += [f"{n} {k}" for k, n in counts.items() if k not in ("answer", "no_answer", "redirect")]
            out.append(f"  Agent {agent}: " + ", ".join(parts))

    if data["errors"]:
        out.append("\nTool errors:")
        for agent, codes in sorted(data["errors"].items()):
            out.append(f"  Agent {agent}: {', '.join(codes)}")

    out.append("\n" + OWN_AGENT_SENTENCE)
    return "\n".join(out)


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    run_id = argv[0] if argv else latest_run_id()
    if not run_id:
        print("No runs in runs/log.jsonl yet.")
        print(OWN_AGENT_SENTENCE)
        return 1
    print(render(run_id))
    return 0


if __name__ == "__main__":
    sys.exit(main())
