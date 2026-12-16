# Agentic Commerce — buy once, answer many

Agent A pays once to read a paid article, then sells cheap 3-question passes to Agent B. All
payments are real x402 payments in test USDC on Base Sepolia. See `ARCHITECTURE.md` for the design.

Each person writes only their own section.

## Akassh — Agent brain and reporting

**Setup.** `pip install -r requirements.txt`, copy `.env.example` to `.env`, and set:
- `AGENT_A_PROVIDER` / `AGENT_A_MODEL` and `AGENT_B_PROVIDER` / `AGENT_B_MODEL`. The two providers must differ,
  for example `anthropic` for A and `openai` for B.
- `ANTHROPIC_API_KEY` and `OPENAI_API_KEY`.

**Run** (start the paywall site first: `uvicorn site.app:app --port 8000`):

| Command | What it does |
|---|---|
| `python main.py demo` | Agent A buys P-2 (answer `y` to approve), starts its answer service. Agent B buys pass R-1 and asks questions. Then the report prints. |
| `python main.py agent A --task "..."` | Runs one agent (A or B). |
| `python report.py [run_id]` | Report for a run (default: the latest): receipts with explorer links, on-chain check, P&L, questions and redirects. |
| `python run_trials.py` | 5 rounds of A then B. Prints `Agent A: x/5 passed` and saves `runs/trials.md`. A's purchase needs a `y` each round. |
| `pytest tests/test_loop.py` | Offline tests for the loop, main, report and trials. No network and no money. |

**Limits enforced around the model:** 0.50 USDC per task, 15 tool calls per run, human approval over 0.10.
The model never sees a private key or wallet. Every payment is checked on chain before it counts.

## Ramya — Sellers (site + A service)

_To be written by Ramya._

## Aruna — Money and safety

_To be written by Aruna._
