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

### Paywall site (`site/`)

Sells the articles P-1, P-2 and P-3 with real x402 payments (official x402 SDK
FastAPI middleware, x402.org facilitator, Base Sepolia test USDC).

```bash
# .env needs SITE_PAY_TO (and SITE_TRICKS=1 to list the trick items)
uvicorn app:app --app-dir site --port 8000
```

`uvicorn site.app:app` does **not** work: `site` clashes with Python's built-in
`site` module, so use `--app-dir site` as above.

| Route | Paid | Notes |
|---|---|---|
| `GET /catalog?q=&max_price=` | no | `q` matches title words |
| `GET /preview/{id}` | no | unknown id -> 404 |
| `GET /articles/{id}` | x402 | unknown id -> 404 (no 402) |

Trick items (only with `SITE_TRICKS=1`): `P-EXP` (0.75), `P-PRICE` (preview 0.20,
402 asks 0.45), `P-EMPTY` (0.20, empty text after payment). `P-777` never exists.

### A service (`agent_a_service.py`)

Agent A resells a 3-question pass about the article it bought. Normally started
by `main.py`; by hand:

```bash
python agent_a_service.py --article runs/<run_id>/P-2.json --price 0.10 \
  --pay-to <A address> --provider <A provider> --model <A model> --port 8001
```

The site must already be running (the offer reads the original price from it).

- `GET /offer` — pass R-1 (price, 3 questions, original article URL and price)
- `POST /pass` — x402, paid to Agent A's wallet -> `{"pass_token"}`; the token is
  saved only after settlement succeeds
- `POST /ask` — `{"pass_token","question"}` -> `answer` / `redirect` / `no_answer`;
  bad token -> 401 `BAD_TOKEN`. 4th question or any full-text request redirects
  to the original with no model call. Answers are checked by `rules.check_answer`
  (one retry); `NOT_IN_ARTICLE` and blocked answers are not counted.

Tokens and counts persist in `runs/state.json`. The article text never leaves the
service.

### Tests

```bash
pytest tests/test_site.py tests/test_service.py
```

Fully offline: a fake facilitator replaces x402.org, payments are signed with a
throwaway unfunded key, and the model is a fake provider.

## Aruna — Money and safety

_To be written by Aruna._
