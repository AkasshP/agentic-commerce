# Agentic Commerce — buy once, answer many

Agent A pays once to read a paid article, then sells cheap 3-question passes to Agent B. All
payments are real x402 payments in test USDC on Base Sepolia. See `ARCHITECTURE.md` for the design.

Each person writes only their own section.

## Akassh — Agent brain and reporting

**Setup.** `pip install -r requirements.txt`, copy `.env.example` to `.env`, and set:
- `AGENT_A_PROVIDER` / `AGENT_A_MODEL` and `AGENT_B_PROVIDER` / `AGENT_B_MODEL`. The two providers must differ,
  for example `anthropic` for A and `openai` for B.
- `ANTHROPIC_API_KEY` and `OPENAI_API_KEY`.

**Free open-model option.** No paid keys needed: put both agents on NVIDIA's hosted endpoints with
two DIFFERENT models (the same model on both sides is refused):
- `NVIDIA_API_KEY` (free key from build.nvidia.com).
- A: `AGENT_A_PROVIDER=nvidia`, `AGENT_A_MODEL=nvidia/nemotron-3.5-lightning-30b-a3b`.
- B: `AGENT_B_PROVIDER=nvidia`, `AGENT_B_MODEL=nvidia/nemotron-3-ultra-550b-a55b`.

A local Ollama model also works for B (`AGENT_B_PROVIDER=ollama`), but small 8B models often write tool
calls as text and get confused in the multi-step phases, so NVIDIA is the recommended setup.

Optional `NVIDIA_BASE_URL` / `OLLAMA_BASE_URL` override the default endpoints. Wallets and test USDC are
still needed: payments are real.

**Run** (start the paywall site first: `uvicorn site.app:app --port 8000`):

| Command | What it does |
|---|---|
| `python main.py demo` | Agent A buys P-2 (answer `y` to approve), starts its answer service. Agent B buys pass R-1 and asks questions. Then the report prints. |
| `python main.py agent A --task "..."` | Runs one agent (A or B). |
| `python report.py [run_id]` | Report for a run (default: the latest): receipts with explorer links, on-chain check, P&L, questions and redirects. |
| `python run_trials.py` | 5 rounds of A then B. Prints `Agent A: x/5 passed` and saves `runs/trials.md`. A's purchase needs a `y` each round. |
| `python dashboard.py` | Live dashboard at http://localhost:8090: wallet balances (start, now, change), each agent's steps, the B→A Q&A as a chat, and payments with explorer links. Reads only `runs/log.jsonl` and public balances. |
| `pytest tests/test_loop.py` | Offline tests for the loop, main, report and trials. No network and no money. |

**Step-by-step control UI.** `python orchestrator.py`, then open http://localhost:8090 (start the site
first). Type a task and a budget (max 0.50), then **Create agents**: Agent A's model drafts a brief for
each agent, and each agent gets its own wallet from `AGENT_WALLET_1_KEY`…`_4_KEY` (or the A/B keys).
**Start search** searches only our catalog. **Next** moves through the phases SEARCH → CHOOSE →
APPROVAL/PAY → INDEX → PUBLISH → B_PASS → QUESTIONS → REPORT → DONE. Each phase pauses at its end.
Purchases over 0.10 show an **Approve / Deny** card; only `POST /approvals/{id}` can approve.
Agent A indexes every article it bought (NVIDIA embeddings, `EMBED_MODEL`) and sells one pass over
all of them. Agent B asks with recommended-question chips, typed questions or **Let B choose**, and
gets formal answers with sources. **Report** shows names, wallets, P&L, Q&A and redirects.
`RAG_MODE=single` uses the old one-article service.

| Command | What it does |
|---|---|
| `python orchestrator.py` | Control UI and API on :8090 (`APPROVAL_MODE=ui`) |
| `python -m rag.service --store-path ... --price 0.10 --pay-to ... --provider ... --model ...` | Multi-article answer service by hand (normally started in PUBLISH) |
| `pytest tests/test_wallets.py tests/test_orchestrator.py tests/test_rag.py` | Offline tests for the control UI work |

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

**Files:** `config.py`, `.env.example`, `rules.py`, `wallet.py`, `chain_check.py`, `tests/test_rules.py`,
`tests/test_cases.py`.

**Setup.** `pip install -r requirements.txt`, copy `.env.example` to `.env`, and set:
- `NETWORK=base-sepolia` (the default). `base-mainnet` is refused unless `MAINNET_NOTE_SENT=<date>` is also
  set, after a note to Bill.
- `AGENT_A_PRIVATE_KEY` and `AGENT_B_PRIVATE_KEY`: two Base Sepolia test wallets. Fund A with about 5 test
  USDC and B with about 1 from a Base Sepolia faucet. Never commit `.env`.
- `SITE_PAY_TO`: the address that receives article payments.

**What each piece does**

| File | Job |
|---|---|
| `config.py` | Network settings (Base Sepolia, test USDC, x402.org facilitator), all limits, the mainnet gate |
| `rules.py` | Every check before money moves: item seen in this run's search, price, task and total budget, blocked sites, human approval over 0.10, 402 price/address/network lock, article check, answer check (≤ 30 words, no 8-word copy), answer service start, 15 tool calls |
| `wallet.py` | Buys with the official x402 SDK: reads the 402, runs the 402 lock *before* signing, pays once, never retries a payment, returns a `Receipt`. The private key never leaves the signer. |
| `chain_check.py` | A payment counts only if Base Sepolia shows a successful tx with a USDC transfer payer → pay-to of the exact amount (waits up to 30 s) |

**Tests**

| Command | What it checks |
|---|---|
| `pytest tests/test_rules.py` | Every rule and error code, the mainnet gate, the wallet against a fake x402 seller, chain checks against a fake chain. No network, no money. |
| `pytest tests/test_cases.py` | The six problem cases (section 9). Rules-level versions always run. Agent-level versions use Akassh's scripted model and need the site running with `SITE_TRICKS=1`; until then they are skipped with the reason. |

Case 5 (4th question is redirected) needs the A service running on :8001 and a fresh paid pass token:
`CASE5_PASS_TOKEN=<token> pytest tests/test_cases.py -k case5`.
